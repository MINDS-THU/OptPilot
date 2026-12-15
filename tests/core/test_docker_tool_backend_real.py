"""Opt-in actual fixed-tool isolation, replay, frozen entrypoint and cancellation."""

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
from optpilot.definition_resources import freeze_directory, freeze_file, materialize_resource
from optpilot.docker_tool_backend import DockerToolBackend
from test_docker_tool_backend import IMAGE


PROGRAM = '''import json,os,pathlib,socket,sys,time
arguments=json.load(sys.stdin)["arguments"]
mode=sys.argv[1]
if mode == "isolation":
    def denied(action):
        try: action(); return False
        except OSError: return True
    def network():
        with socket.socket() as connection:
            connection.settimeout(.1); connection.connect(("198.51.100.1",12345))
    print(json.dumps({"value":arguments["value"], "uid":os.getuid(),
        "resources":json.loads(os.environ["OPTPILOT_RESOURCES"]),
        "host_file_denied":denied(lambda:pathlib.Path(arguments["host_file"]).read_text()),
        "network_denied":denied(network), "secret":os.environ.get("OPTPILOT_TOOL_SECRET"),
        "source_readonly":denied(lambda:pathlib.Path("main.py").write_text("changed"))}))
elif mode == "echo":
    print(json.dumps(arguments))
elif mode == "invalid":
    print('"unexpected-string"')
elif mode == "pause":
    time.sleep(60)
    print("null")
'''


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1", "opt-in actual fixed Docker tools")
class DockerToolBackendRealTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="optpilot-real-tools-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "main.py").write_text(PROGRAM)
        resource = freeze_directory(self.store, self.source)
        self.tools = {name: {"program": {"source": resource, "command": ["python3", "main.py", name]},
                            "arguments_schema": True, "result_schema": {"type": "integer"} if name == "invalid" else True}
                      for name in ("echo", "isolation", "invalid", "pause")}
        self.backend = self.open()
        self.evidence = {"test": self.id(), "image": IMAGE, "executions": [], "cleanup": []}
        self.addCleanup(self.cleanup)

    def open(self):
        return DockerToolBackend(self.root / "backend", resource_store=self.store, image_id=IMAGE,
                                 tools=self.tools, meter_execution_count=True, timeout_seconds=30, max_output_bytes=4096)

    def prepare(self, name, arguments):
        prepared = self.backend.prepare_tool(name, arguments, [{"meter": EXECUTION_COUNT_METER, "limit": 1, "enforcement": "hard"}])
        self.assertTrue(prepared["ready"], prepared)
        self.assertEqual(prepared["estimates"], {EXECUTION_COUNT_METER: 1})
        return prepared["request"]

    def finish(self, submission):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            state = self.backend.inspect(submission)
            if state["status"] in ("succeeded", "failed", "cancelled", "rejected") and not state["uncertainty"]:
                result = self.backend.submission_result(submission)
                if result["status"] != "pending":
                    self.evidence["executions"].append({"submission": submission, "state": state, "result": result})
                    return state, result
            time.sleep(.05)
        self.fail(str(state))

    def cleanup(self):
        native = self.backend.execution
        with native.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            job = native.journal.read(submission)
            target = job["container_id"] or job["name"]
            observed = native._command(["container", "inspect", target])
            if observed.returncode == 0:
                data = json.loads(observed.stdout)[0]
                self.evidence.setdefault("containers", []).append({"id": data["Id"], "image": data["Image"],
                    "network": data["HostConfig"]["NetworkMode"], "mounts": data["Mounts"], "state": data["State"]})
                removed = native._command(["container", "rm", "--force", data["Id"]])
                self.assertEqual(removed.returncode, 0, removed.stderr)
            absent = native._command(["container", "inspect", target])
            stderr = absent.stderr.decode(errors="replace")
            self.assertNotEqual(absent.returncode, 0)
            self.assertIn("No such", stderr)
            self.evidence["cleanup"].append({"target": target, "confirmed_absent": True, "stderr": stderr})
        if location := os.environ.get("OPTPILOT_TOOL_EVIDENCE"):
            destination = Path(location)
            destination.mkdir(parents=True, exist_ok=True)
            (destination / (self._testMethodName + ".json")).write_text(json.dumps(self.evidence, indent=2) + "\n")
        for directory, _, _ in os.walk(self.root):
            os.chmod(directory, 0o755)

    def test_fixed_program_isolated_from_secret_network_and_reference_shaped_grants(self):
        private = self.root / "private.txt"
        private.write_text("ungranted-secret")
        ref = freeze_file(self.store, private)
        arguments = {"value": None, "resource": ref, "host_file": str(private)}
        request = self.prepare("isolation", arguments)
        self.assertEqual(request["execution"]["input"]["resources"], [])
        (self.source / "main.py").write_text("raise AssertionError('mutable source must not run')")
        with patch.dict(os.environ, {"OPTPILOT_TOOL_SECRET": "never-forwarded"}):
            self.backend.submit("isolated", request)
            _, result = self.finish("isolated")
        self.assertEqual(result["status"], "available", result)
        self.assertEqual(result["value"], {"value": None, "uid": 65532, "resources": {}, "host_file_denied": True,
                                         "network_denied": True, "secret": None, "source_readonly": True})
        self.assertEqual(self.backend.final_usage("isolated"), result["usage"])
        self.evidence["source_mutation_ignored"] = True
        self.evidence["reference_shaped_data_did_not_grant_file"] = True

    def test_frozen_controller_receipt_loss_reopens_original_native_and_one_count(self):
        request = self.prepare("echo", {"answer": 42})
        binding = self.backend.binding(self.store)
        frozen = materialize_resource(self.store, binding["adapter"]["source"], self.root / "frozen")
        saved = self.root / "request.json"
        saved.write_text(json.dumps({"config": self.backend.config, "request": request}))
        code = '''import json,os,sys
from pathlib import Path
from optpilot.docker_tool_backend import DockerToolBackend
saved=json.loads(Path(sys.argv[1]).read_text())
backend=DockerToolBackend(**saved["config"])
original=backend.execution._command
def command(arguments,**kwargs):
    result=original(arguments,**kwargs)
    if arguments[:2] == ["container","start"]: os._exit(73)
    return result
backend.execution._command=command
backend.submit("original", saved["request"])
'''
        child = subprocess.run([sys.executable, "-c", code, str(saved)], cwd=frozen,
                               env={**os.environ, "PYTHONPATH": str(frozen)}, capture_output=True, timeout=30)
        self.assertEqual(child.returncode, 73, child.stderr.decode())
        self.backend = self.open()
        first = self.backend.inspect("original")
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.backend.submit("original", request), range(2)))
        state, result = self.finish("original")
        self.assertEqual({item["backend_execution_id"] for item in responses}, {first["backend_execution_id"]})
        self.assertEqual(state["backend_execution_id"], first["backend_execution_id"])
        self.assertEqual(result["value"], {"answer": 42})
        self.assertEqual([row["amount"] for row in result["usage"] if row["meter"] == EXECUTION_COUNT_METER], [1])
        self.assertEqual(self.backend.budget_usage("original"), [row for row in result["usage"] if row["meter"] == EXECUTION_COUNT_METER])
        self.assertEqual(self.backend.final_usage("original"), result["usage"])
        self.assertEqual(self.open().results(state["backend_execution_id"]), result)
        # Exercise the actual frozen Adapter command; opening/preparing adds no job.
        lines = [{"id": "open", "method": "open", "params": {"config": binding["config"], "credentials": {}}},
                 {"id": "prepare", "method": "prepare_tool", "params": {"name": "echo", "arguments": None, "limits": []}}]
        rpc = subprocess.run(binding["adapter"]["command"], cwd=frozen, env={**os.environ, "PYTHONPATH": str(frozen)},
                             input="".join(json.dumps(line) + "\n" for line in lines), text=True, capture_output=True, timeout=30)
        self.assertEqual(rpc.returncode, 0, rpc.stderr)
        replies = [json.loads(line) for line in rpc.stdout.splitlines()]
        self.assertTrue(all(reply["result"]["outcome"] == "ok" for reply in replies), replies)
        self.assertEqual(replies[0]["result"]["value"], self.backend.describe())
        self.assertTrue(replies[1]["result"]["value"]["ready"])
        self.evidence.update(frozen_backend_source=binding["adapter"]["source"], controller_exit_code=child.returncode,
                             frozen_entrypoint_verified=True, duplicate_retry_native_id=first["backend_execution_id"])

    def test_invalid_business_result_and_running_cancel_keep_native_costs(self):
        invalid = self.prepare("invalid", {})
        self.backend.submit("invalid", invalid)
        _, result = self.finish("invalid")
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(self.backend.final_usage("invalid"), result["usage"])
        request = self.prepare("pause", None)
        state = self.backend.submit("pause", request)
        self.assertIsNone(self.backend.final_usage("pause"))
        self.backend.cancel_submission("pause", request)
        stopped, cancelled_result = self.finish("pause")
        self.assertEqual(stopped["backend_execution_id"], state["backend_execution_id"])
        self.assertIn(stopped["status"], ("cancelled", "failed"))
        self.assertNotEqual(cancelled_result["status"], "available")
        self.assertEqual(self.backend.final_usage("pause"), cancelled_result["usage"])

    def test_cancel_created_container_never_starts_payload_or_counts_an_execution(self):
        request = self.prepare("echo", {"must_not_run": True})
        original = self.backend.execution._dispatch_before_deadline
        def interrupt_before_start(submission, job, arguments):
            if arguments[:2] == ["container", "start"]:
                raise SystemExit("controller ended before start intent")
            return original(submission, job, arguments)
        with patch.object(self.backend.execution, "_dispatch_before_deadline", side_effect=interrupt_before_start):
            with self.assertRaises(SystemExit):
                self.backend.submit("created", request)
        self.backend = self.open()
        stopped = self.backend.cancel_submission("created", request)
        self.assertEqual(stopped["status"], "cancelled")
        self.assertFalse(stopped["uncertainty"])
        self.assertEqual(self.backend.submit("created", request), stopped)
        state, result = self.finish("created")
        self.assertEqual(state["backend_execution_id"], stopped["backend_execution_id"])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.backend.final_usage("created"), [])
        self.assertEqual(self.backend.budget_usage("created"), [])
        native = self.backend.execution._command(["container", "inspect", stopped["backend_execution_id"]])
        self.assertEqual(native.returncode, 0)
        self.assertEqual(json.loads(native.stdout)[0]["State"]["Status"], "created")


if __name__ == "__main__":
    unittest.main()
