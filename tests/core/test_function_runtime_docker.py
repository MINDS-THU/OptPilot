"""Opt-in real Docker function execution; never silently downloads an image."""

from copy import deepcopy
import os
import subprocess
import time
import unittest
from unittest.mock import patch

import test_evaluation_ledger as ledger_fixture
from optpilot._evaluation_computations import admit_computation
from optpilot._evaluation_executions import read_execution
from optpilot.definition_resources import freeze_directory, freeze_file
from optpilot.definition_store import register_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.function_runtime import resolve_function_runtime, run_computation


_IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for real isolated execution")
class DockerFunctionRuntimeTest(unittest.TestCase):
    def setUp(self):
        from optpilot.docker_execution_backend import DockerExecutionBackend

        ledger_fixture.EvaluationLedgerTest.setUp(self)
        self.backend_type = DockerExecutionBackend
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", _IMAGE)
        self.backend = self.new_backend()
        self.counter = 0
        self.containers = set()
        self.addCleanup(self.clean_containers)

    def new_backend(self):
        return self.backend_type(self.root / "backend", resource_store=self.store, image_id=self.image,
                                 timeout_seconds=4, max_output_bytes=4096)

    def clean_containers(self):
        for identity in self.containers:
            subprocess.run(["docker", "rm", "--force", identity], capture_output=True, timeout=15, check=False)

    def admit(self, code, input=None, *, grants=()):
        self.counter += 1
        source = self.root / ("function-" + str(self.counter))
        source.mkdir()
        (source / "function.py").write_text(code)
        function = {"source": freeze_directory(self.store, source), "command": ["python3", "function.py"]}
        document = deepcopy(self.document)
        document["spec"]["permissions"] = function
        identity = "docker-function-" + str(self.counter)
        version = register_definition(self.store, document, artifact_id=identity)["ref"]
        allocate_evaluation(self.store, version, self.runtime, run_id=identity)
        admit_evaluation(self.store, identity, resolution={})
        resolution = resolve_function_runtime(self.store, identity, owner_version=version,
            function_pointer="/spec/permissions", input=input, grants=grants, backend=self.backend,
            max_output_bytes=4096)
        record = admit_computation(self.store, identity, purpose="permissions", owner_version=version,
            function_pointer="/spec/permissions", cause_key="function", input=input, resolution=resolution)
        return record, source

    def wait(self, computation):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            result = run_computation(self.store, computation["computation_id"], backend=self.backend)
            for identity in result["attempts"]:
                execution = read_execution(self.store, identity)
                if execution["backend_execution_id"]:
                    self.containers.add(execution["backend_execution_id"])
            if result["finished_at"] is not None:
                return result
            time.sleep(0.05)
        self.fail("Real function did not acquire a terminal result within 45 seconds.")

    def test_real_json_result_frozen_source_and_exact_retry_after_provider_reopen(self):
        computation, source = self.admit("import json,sys\nprint(json.dumps(json.load(sys.stdin)))\n", {"null": None, "zero": 0})
        (source / "function.py").write_text("raise RuntimeError('changed source must not run')\n")
        result = self.wait(computation)
        self.assertEqual(result.get("output"), {"null": None, "zero": 0}, result.get("error"))
        self.assertEqual(len(result["attempts"]), 1)
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["state"]["status"], "succeeded")
        self.backend = self.new_backend()
        self.assertEqual(self.wait(computation), result)

    def test_later_result_observation_finishes_in_the_same_core_call(self):
        computation, _ = self.admit("print('false')\n")
        submit = self.backend.submit

        def submit_with_earlier_state(identity, request):
            state = submit(identity, request)
            native_id = state["backend_execution_id"]
            self.containers.add(native_id)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                later = self.backend.inspect(identity, native_id)
                if later["status"] == "succeeded" and not later["uncertainty"]:
                    return {**state, "status": "running", "uncertainty": False}
                time.sleep(0.05)
            self.fail("The original Docker Function did not exit.")

        with patch.object(self.backend, "submit", side_effect=submit_with_earlier_state) as submit_mock:
            result = run_computation(self.store, computation["computation_id"], backend=self.backend)
        submit_mock.assert_called_once()
        self.assertIsNotNone(result["finished_at"])
        self.assertIs(result["output"], False)
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["state"]["status"], "succeeded")
        self.assertEqual(execution["result"]["status"], "available")

    def test_real_response_loss_recovers_same_container_without_rerunning(self):
        computation, _ = self.admit("import json,uuid\nprint(json.dumps(str(uuid.uuid4())))\n")
        submit = self.backend.submit
        observed = []

        def lose_response(identity, request):
            state = submit(identity, request)
            observed.append(state)
            if state.get("backend_execution_id"):
                self.containers.add(state["backend_execution_id"])
            raise ConnectionError("injected loss after actual Docker submit")

        with patch.object(self.backend, "submit", side_effect=lose_response), self.assertRaises(ConnectionError):
            run_computation(self.store, computation["computation_id"], backend=self.backend)
        self.backend = self.new_backend()
        result = self.wait(computation)
        self.assertIn("output", result, result.get("error"))
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["backend_execution_id"], observed[0]["backend_execution_id"])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(self.wait(computation), result)

    def test_real_function_has_only_readonly_explicit_grants_and_no_host_channels(self):
        allowed_path, hidden_path = self.root / "allowed.txt", self.root / "hidden.txt"
        allowed_path.write_text("frozen grant")
        hidden_path.write_text("private host data")
        allowed, hidden = freeze_file(self.store, allowed_path), freeze_file(self.store, hidden_path)
        directory_path = self.root / "granted-directory"
        directory_path.mkdir()
        (directory_path / "empty").mkdir()
        (directory_path / "data.txt").write_text("directory grant")
        directory = freeze_directory(self.store, directory_path)
        code = '''import json,os,pathlib,signal,socket,sys
value=json.load(sys.stdin)
resources=json.loads(os.environ['OPTPILOT_RESOURCES'])
def blocked(action):
    try:
        action()
        return False
    except (OSError, PermissionError):
        return True
def connect():
    with socket.socket() as client:
        client.settimeout(0.2)
        client.connect(('1.1.1.1',53))
path=pathlib.Path(resources[value['allowed']['ref']])
directory=pathlib.Path(resources[value['directory']['ref']])
print(json.dumps({'mapping':sorted(resources),'value':path.read_text(),
    'directory_value':(directory/'data.txt').read_text(),'empty_directory':(directory/'empty').is_dir(),
    'directory_readonly':blocked(lambda:(directory/'new').write_text('overwrite')),
    'source_readonly':blocked(lambda:pathlib.Path('function.py').write_text('overwrite')),
    'grant_readonly':blocked(lambda:path.write_text('overwrite')),
    'grant_chmod_denied':blocked(lambda:path.chmod(0o777)),
    'host_hidden':blocked(lambda:pathlib.Path(value['host_path']).read_text()),
    'guardian_protected':blocked(lambda:os.kill(os.getppid(),signal.SIGTERM)),
    'network_denied':blocked(connect),'uid':os.getuid(),
    'secret':os.environ.get('OPTPILOT_TEST_SECRET'),
    'channels':[key for key in os.environ if key.startswith('OPTPILOT_')]}))
'''
        computation, _ = self.admit(code, {"allowed": allowed, "directory": directory, "hidden": hidden, "host_path": str(hidden_path)},
                                     grants=[allowed, directory])
        allowed_path.write_text("changed host grant")
        with patch.dict(os.environ, {"OPTPILOT_TEST_SECRET": "host-only"}):
            result = self.wait(computation)
        self.assertIn("output", result, result.get("error"))
        output = result["output"]
        self.assertEqual(output["mapping"], sorted([allowed["ref"], directory["ref"]]))
        self.assertEqual(output["value"], "frozen grant")
        self.assertEqual(output["directory_value"], "directory grant")
        self.assertTrue(output["empty_directory"])
        self.assertNotEqual(output["uid"], 0)
        self.assertIsNone(output["secret"])
        self.assertEqual(output["channels"], ["OPTPILOT_RESOURCES"])
        for flag in ("source_readonly", "grant_readonly", "directory_readonly", "grant_chmod_denied", "host_hidden", "guardian_protected", "network_denied"):
            self.assertTrue(output[flag], flag)

    def test_real_nonzero_malformed_empty_and_flood_outputs_fail_with_diagnostics(self):
        for code in ("import sys\nprint('0')\nsys.stderr.write('diagnostic')\nraise SystemExit(7)\n",
                     "print('{} {}')\n", "pass\n", "print('x'*100000)\n"):
            with self.subTest(code=code):
                result = self.wait(self.admit(code)[0])
                self.assertNotIn("output", result)
                self.assertIsNotNone(result["error"])
                diagnostics = result["error"]["diagnostics"]
                if diagnostics:
                    self.assertLessEqual(len(diagnostics["stdout"].encode()), 4096)
                    self.assertLessEqual(len(diagnostics["stderr"].encode()), 4096)


if __name__ == "__main__":
    unittest.main()
