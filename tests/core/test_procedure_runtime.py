"""Actual trusted procedure pipes, durable handoff and restart identities."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.procedure_runtime import LocalProcedureBackend, ProcedureConflict, _python_identity
from optpilot.sdk.protocol import error_result
from optpilot._procedure_broker import _signal_child


SERVICES = {"read_definition": {"params_schema": {"type": "object", "additionalProperties": False,
              "required": ["ref"], "properties": {"ref": {"type": "string"}}}, "result_schema": {}}}
PRELUDE = "import sys,json,os,pathlib,time\nstart=json.loads(sys.stdin.readline())\n"


@unittest.skipUnless(os.name == "posix", "Trusted local procedure host currently requires POSIX")
class ProcedureRuntimeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-procedure-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        self.backend = self.open()
        self.count = 0
        self.submissions = set()
        self.owned_children = set()
        self.addCleanup(self.cleanup)

    def open(self, **kwargs):
        return LocalProcedureBackend(self.root / "backend", resource_store=self.store,
                                     max_line_bytes=16384, max_stderr_bytes=1024, **kwargs)

    def test_equivalent_python_path_reopens_the_fixed_procedure_host(self):
        executable = Path(sys.executable)
        alias = executable.parent / ".." / executable.parent.name / executable.name

        reopened = self.open(python_executable=str(alias))

        self.assertEqual(reopened.backend_id, self.backend.backend_id)
        self.assertEqual(reopened.config, self.backend.config)
        self.assertEqual(reopened.binding(self.store), self.backend.binding(self.store))
        self.assertEqual(reopened.config["python_executable"], str(executable.parent / executable.name))
        self.assertEqual(reopened.python["prefix"], sys.prefix)
        self.assertEqual(_python_identity(sys.executable)["prefix"], sys.prefix)

    def test_python_identity_does_not_write_bytecode(self):
        runtime = self.root / "runtime"
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", "--without-pip", str(runtime)],
                       check=True, timeout=15)
        python = runtime / "bin/python"
        site = Path(subprocess.check_output(
            [python, "-I", "-B", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True, timeout=10).strip())
        marker = self.root / "identity-probe"
        (site / "sitecustomize.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8")
        self.assertEqual(_python_identity(python)["prefix"], str(runtime))
        self.assertTrue(marker.is_file())
        self.assertEqual(list(site.rglob("*.pyc")), [])

    def cleanup(self):
        for submission in self.submissions:
            try:
                state = self.backend.inspect(submission)
                self.backend.cancel(state["backend_execution_id"])
            except (ValueError, OSError):
                continue
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            live = [submission for submission in self.submissions
                    if self.backend.store.read(submission)["phase"] != "terminal"
                    and self.backend.inspect(submission)["native"]["broker_alive"]]
            if not live:
                break
            time.sleep(0.02)
        for pid in self.owned_children:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def input(self, code, *, options=None, services=None):
        self.count += 1
        source = self.root / ("source-" + str(self.count))
        source.mkdir()
        (source / "main.py").write_text(code)
        reference = freeze_directory(self.store, source)
        program = {"source": reference, "command": [sys.executable, "main.py"], "options_schema": {}}
        function = {"source": reference, "command": [sys.executable, "main.py"]}
        evaluation = {"procedure": program, "procedure_options": options, "permissions": function,
                      "instances": [], "participants": {}, "assignments": [], "environments": {},
                      "trials": {}, "budget": {"limits": []}, "report": {}}
        return {"program": program, "start": {"type": "program_started", "program_run_id": "procedure-" + str(self.count),
                "role": "procedure", "options": options, "evaluation": evaluation},
                "services": deepcopy(SERVICES if services is None else services)}

    def prepare(self, code, **kwargs):
        value = self.input(code, **kwargs)
        prepared = self.backend.prepare(value, [])
        self.assertTrue(prepared["ready"], prepared)
        return prepared["request"]

    def submit(self, request, name=None):
        name = name or request["input"]["start"]["program_run_id"]
        self.submissions.add(name)
        self.backend.submit(name, request)
        return name

    def until(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.02)
        self.fail("Procedure did not reach expected observed state before timeout.")

    def pending(self, submission, count=1):
        return self.until(lambda: (rows if len(rows := self.backend.poll_requests(submission)) >= count else None))

    def terminal(self, submission):
        state = self.until(lambda: (state if (state := self.backend.inspect(submission))["status"]
                         in ("succeeded", "failed", "cancelled") and not state["uncertainty"] else None))
        return state, self.backend.results(state["backend_execution_id"])

    def test_actual_start_null_and_out_of_order_replies_survive_reopen(self):
        request = self.prepare(PRELUDE + '''assert start['role']=='procedure' and start['options'] is None
for identity in ('one','two'):
    print(json.dumps({'id':identity,'method':'read_definition','params':{'ref':identity}}),flush=True)
responses=[json.loads(sys.stdin.readline()),json.loads(sys.stdin.readline())]
assert [r['id'] for r in responses]==['two','one']
assert responses[0]['value'] is None and responses[1]['value']==0
print('diagnostic',file=sys.stderr)
''')
        submission = self.submit(request)
        rows = self.pending(submission, 2)
        before = self.backend.inspect(submission)
        self.assertEqual([row["request"]["id"] for row in rows], ["one", "two"])
        self.backend = self.open()
        self.assertEqual(self.backend.inspect(submission)["native"]["child_pid"], before["native"]["child_pid"])
        self.backend.reply(submission, {"id": "two", "outcome": "ok", "value": None})
        self.backend.reply(submission, {"id": "one", "outcome": "ok", "value": 0})
        state, result = self.terminal(submission)
        self.assertEqual(state["status"], "succeeded", (state, result))
        self.assertEqual(result["value"]["stderr"], "diagnostic\n")
        self.assertEqual(result["value"]["exit_code"], 0)
        self.assertEqual(result["usage"], self.backend.results(state["backend_execution_id"])["usage"])

    def test_exact_request_retry_terminal_replay_conflict_and_unconfirmed_evolution(self):
        code = PRELUDE + '''request={'id':'same','method':'read_definition','params':{'ref':'original'}}
print(json.dumps(request),flush=True)
assert json.loads(sys.stdin.readline())['outcome']=='unconfirmed'
print(json.dumps(request),flush=True)
assert json.loads(sys.stdin.readline())['outcome']=='unconfirmed'
reply=json.loads(sys.stdin.readline())
assert reply['outcome']=='ok' and reply['value']==0
print(json.dumps(request),flush=True)
assert json.loads(sys.stdin.readline())==reply
request['params']['ref']='different'
print(json.dumps(request),flush=True)
conflict=json.loads(sys.stdin.readline())
assert conflict['outcome']=='rejected' and conflict['error']['code']=='identity_conflict'
'''
        submission = self.submit(self.prepare(code))
        self.pending(submission)
        self.backend.reply(submission, {"id": "same", **error_result("unconfirmed", "pending", "still processing")})
        self.until(lambda: self.backend.request_state(submission, "same")["delivery_counts"].get("sent", 0) >= 2)
        self.backend.reply(submission, {"id": "same", "outcome": "ok", "value": 0})
        state, _ = self.terminal(submission)
        self.assertEqual(state["status"], "succeeded", state)
        with self.assertRaises(ProcedureConflict):
            self.backend.reply(submission, {"id": "same", "outcome": "ok", "value": 1})
        saved = self.backend.request_state(submission, "same")
        self.assertEqual(saved["request"]["params"], {"ref": "original"})
        self.assertEqual(saved["reply"]["value"], 0)
        with sqlite3.connect(self.backend.store.path) as db:
            kinds = {row[0] for row in db.execute("SELECT kind FROM evidence")}
        self.assertIn("request_identity_conflict", kinds)
        self.assertIn("terminal_reply_conflict", kinds)

    def test_real_controller_process_loss_keeps_original_program_and_one_effect(self):
        counter = self.root / "effects.txt"
        request = self.prepare(PRELUDE + '''with open(start['options']['counter'],'a') as stream: stream.write('effect\\n')
print(json.dumps({'id':'q','method':'read_definition','params':{'ref':'original'}}),flush=True)
assert json.loads(sys.stdin.readline())['value']==42
''', options={"counter": str(counter)})
        prepared = self.root / "request.json"
        prepared.write_text(json.dumps(request))
        code = '''import os,sys,json,time
from optpilot.procedure_runtime import LocalProcedureBackend
b=LocalProcedureBackend(sys.argv[1],resource_store=sys.argv[2],max_line_bytes=16384,max_stderr_bytes=1024)
b.submit('lost-controller',json.load(open(sys.argv[3])))
for _ in range(400):
    if b.poll_requests('lost-controller'): os._exit(73)
    time.sleep(.02)
raise RuntimeError('no actual request')
'''
        self.submissions.add("lost-controller")
        process = subprocess.run([sys.executable, "-c", code, str(self.root / "backend"), str(self.store), str(prepared)],
                                 capture_output=True, timeout=15)
        self.assertEqual(process.returncode, 73, process.stderr.decode())
        before = self.backend.inspect("lost-controller")
        self.backend = self.open()
        self.backend.submit("lost-controller", request)
        after = self.backend.inspect("lost-controller")
        self.assertEqual(before["native"]["child_pid"], after["native"]["child_pid"])
        self.assertEqual(before["backend_execution_id"], after["backend_execution_id"])
        self.backend.reply("lost-controller", {"id": "q", "outcome": "ok", "value": 42})
        self.assertEqual(self.terminal("lost-controller")[0]["status"], "succeeded")
        self.backend.submit("lost-controller", request)
        self.assertEqual(counter.read_text(), "effect\n")

    def test_broker_death_is_unknown_and_cannot_blindly_restart_or_signal_by_pid(self):
        request = self.prepare(PRELUDE + "time.sleep(60)\n")
        submission = self.submit(request)
        state = self.until(lambda: (state if (state := self.backend.inspect(submission))["status"] == "running" else None))
        self.owned_children.add(state["native"]["child_pid"])
        os.kill(state["native"]["broker_pid"], signal.SIGKILL)
        self.until(lambda: not self.backend.inspect(submission)["native"]["broker_alive"])
        self.backend = self.open()
        with patch.object(self.backend, "_launch_broker") as launch:
            result = self.backend.submit(submission, request)
            launch.assert_not_called()
        self.assertTrue(result["uncertainty"])
        self.assertEqual(result["status"], "running")
        self.assertEqual(self.backend.results(result["backend_execution_id"])["status"], "pending")
        self.assertFalse(self.backend.cancel(result["backend_execution_id"])["accepted"])

    def test_start_intent_before_dispatch_loss_never_launches_again(self):
        request = self.prepare(PRELUDE + "raise RuntimeError('must not execute')\n")
        self.submissions.add("before-dispatch")
        with patch.object(self.backend, "_launch_broker", side_effect=OSError):
            first = self.backend.submit("before-dispatch", request)
        self.assertTrue(first["uncertainty"])
        self.backend = self.open()
        with patch.object(self.backend, "_launch_broker") as launch:
            self.assertTrue(self.backend.submit("before-dispatch", request)["uncertainty"])
            launch.assert_not_called()

    def test_schema_limits_and_fixed_program_options_runtime(self):
        value = self.input(PRELUDE)
        self.assertFalse(self.backend.prepare(value, [{"meter": "wall_time_seconds"}])["ready"])
        for modify in (
            lambda x: x["start"].update(role="generator"),
            lambda x: x["start"].update(instances=[]),
            lambda x: x["start"].update(options=0),
            lambda x: x["services"]["read_definition"].update(result_schema={"$ref": "https://invalid.example/x"}),
            lambda x: x["start"].update(evaluation={}),
        ):
            changed = deepcopy(value)
            modify(changed)
            self.assertFalse(self.backend.prepare(changed, [])["ready"])
        prepared = self.backend.prepare(value, [])
        with patch.object(self.backend, "_launch_broker", side_effect=OSError):
            submission = self.submit(prepared["request"])
        changed = deepcopy(prepared["request"])
        changed["input"]["services"]["read_definition"]["result_schema"] = {"type": "null"}
        with self.assertRaises(ProcedureConflict):
            self.backend.submit(submission, changed)
        with self.assertRaises(ProcedureConflict):
            LocalProcedureBackend(self.root / "backend", resource_store=self.store, max_line_bytes=32768,
                                  max_stderr_bytes=1024)

    def test_bad_request_schema_is_rejected_without_controller_dispatch(self):
        request = self.prepare(PRELUDE + '''print(json.dumps({'id':'bad','method':'read_definition','params':{'ref':0}}),flush=True)
r=json.loads(sys.stdin.readline())
assert r['outcome']=='rejected' and r['error']['code']=='invalid_params'
print(json.dumps({'id':'unknown','method':'do_not_exist','params':{}}),flush=True)
assert json.loads(sys.stdin.readline())['outcome']=='unsupported'
''')
        submission = self.submit(request)
        self.assertEqual(self.terminal(submission)[0]["status"], "succeeded")
        self.assertEqual(self.backend.poll_requests(submission), [])

    def test_bounded_stderr_malformed_output_and_cancel_actual_wait(self):
        request = self.prepare(PRELUDE + "sys.stderr.write('x'*100000); sys.stderr.flush()\n")
        submission = self.submit(request)
        _, result = self.terminal(submission)
        self.assertEqual(len(result["value"]["stderr"].encode()), 1024)
        self.assertEqual(result["value"]["stderr_bytes"], 100000)
        self.assertTrue(result["value"]["stderr_truncated"])
        for output in ('print("{bad}",flush=True)', 'print("x"*20000,flush=True)',
                       'sys.stdout.write("{}")', 'print(\'{"id":"q","id":"x","method":"read_definition","params":{}}\',flush=True)'):
            with self.subTest(output=output):
                submission = self.submit(self.prepare(PRELUDE + output + "\n"))
                state, result = self.terminal(submission)
                self.assertEqual(state["status"], "failed")
                self.assertIsNotNone(result["value"]["protocol_error"])
        submission = self.submit(self.prepare(PRELUDE + "time.sleep(60)\n"))
        state = self.until(lambda: (state if (state := self.backend.inspect(submission))["status"] == "running" else None))
        self.assertTrue(self.backend.cancel(state["backend_execution_id"])["accepted"])
        state, result = self.terminal(submission)
        self.assertEqual(state["status"], "cancelled")
        self.assertIsNotNone(result["value"]["exit_code"])

    def test_frozen_actual_backend_binding_entrypoint_and_same_submission_concurrency(self):
        binding = self.backend.binding(self.store)
        source = materialize_resource(self.store, binding["adapter"]["source"], self.root / "frozen-host")
        request = {"id": "open", "method": "open", "params": {"config": binding["config"], "credentials": {}}}
        process = subprocess.run(binding["adapter"]["command"], cwd=source,
                                 input=(json.dumps(request) + "\n").encode(), capture_output=True, timeout=15)
        self.assertEqual(process.returncode, 0, process.stderr.decode())
        self.assertEqual(json.loads(process.stdout)["value"]["backend_id"], self.backend.backend_id)
        counter = self.root / "concurrent-effects"
        native = self.prepare(PRELUDE + "pathlib.Path(start['options']).open('a').write('effect\\n')\n", options=str(counter))
        self.submissions.add("concurrent")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.backend.submit("concurrent", native), range(2)))
        self.assertEqual(results[0]["backend_execution_id"], results[1]["backend_execution_id"])
        self.assertEqual(self.terminal("concurrent")[0]["status"], "succeeded")
        self.assertEqual(counter.read_text(), "effect\n")

    def test_reply_schema_is_checked_before_outbox_and_zero_options_use_frozen_source(self):
        request = self.prepare(PRELUDE + '''assert start['options']==0
print(json.dumps({'id':'q','method':'read_definition','params':{'ref':'frozen'}}),flush=True)
assert json.loads(sys.stdin.readline())['value'] is None
''', options=0, services={"read_definition": {"params_schema": SERVICES["read_definition"]["params_schema"],
                                             "result_schema": {"type": "null"}}})
        (self.root / ("source-" + str(self.count)) / "main.py").write_text("raise RuntimeError('mutated author source')")
        submission = self.submit(request)
        self.pending(submission)
        with self.assertRaises(Exception):
            self.backend.reply(submission, {"id": "q", "outcome": "ok", "value": 0})
        self.assertIsNone(self.backend.request_state(submission, "q")["reply"])
        self.backend.reply(submission, {"id": "q", "outcome": "ok", "value": None})
        self.assertEqual(self.terminal(submission)[0]["status"], "succeeded")

    def test_program_identity_cannot_be_rebound_and_history_loss_cannot_relaunch(self):
        request = self.prepare(PRELUDE)
        self.submissions.add("original")
        with patch.object(self.backend, "_launch_broker", side_effect=OSError):
            self.backend.submit("original", request)
        with self.assertRaises(ProcedureConflict):
            self.backend.submit("different-submission", request)
        with sqlite3.connect(self.backend.store.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE kind='program_identity_conflict'").fetchone()[0], 1)
        self.backend.store.path.unlink()
        self.submissions.clear()
        with self.assertRaisesRegex(ValueError, "history is missing"):
            self.open()

    def test_poll_bounds_unknown_owners_and_terminal_diagnostics_clock_uncertainty(self):
        submission = self.submit(self.prepare(PRELUDE + "os.write(2,b'\\xff'*1024)\n"))
        state, result = self.terminal(submission)
        self.assertTrue(result["value"]["stderr_truncated"])
        self.assertLessEqual(len(result["value"]["stderr"].encode()), 1024)
        for value in (True, 0, -1, 501, 1.5):
            with self.assertRaises(ValueError):
                self.backend.poll_requests(submission, limit=value)
        with self.assertRaises(ValueError):
            self.backend.poll_requests("unknown")
        with self.assertRaises(ValueError):
            self.backend.reply(submission, {"id": "unknown", "outcome": "ok", "value": None})
        run = self.backend.store.read(submission)
        self.backend.store.update(submission, ended_at=run["accepted_at"] - 1)
        uncertain_usage = self.backend.results(state["backend_execution_id"])
        self.assertEqual(uncertain_usage["status"], "available")
        self.assertEqual(uncertain_usage["usage"], [])
        self.assertTrue(uncertain_usage["issues"])

    def test_signal_race_uses_actual_wait_result_and_does_not_signal_reaped_pid(self):
        from unittest.mock import Mock
        child = Mock(pid=123)
        child.poll.side_effect = [None, 0]
        with patch("optpilot._procedure_broker.os.killpg", side_effect=PermissionError):
            _signal_child(child, signal.SIGKILL)
        child.poll.side_effect = [0]
        with patch("optpilot._procedure_broker.os.killpg") as kill:
            _signal_child(child, signal.SIGKILL)
            kill.assert_not_called()
        child.poll.side_effect = [None, None]
        child.send_signal.side_effect = PermissionError
        with patch("optpilot._procedure_broker.os.killpg", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                _signal_child(child, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
