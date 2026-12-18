"""Actual Generator/procedure tool calls, controller loss and orphan cleanup."""

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from interactive_job_shop_fixture import INITIALIZATION_SCHEMA
from test_interaction_generator_docker import build_generator_evaluation
import test_interaction_evaluation_docker as baseline
from optpilot._experiment_store import database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._docker_execution_contract import EXECUTION_COUNT_METER
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.docker_tool_backend import DockerToolBackend


CLIENT = '''
import json, sys, time
json.loads(sys.stdin.readline())
def call(identity, method, **params):
    request = {"id": identity, "method": method, "params": params}
    print(json.dumps(request), flush=True)
    while True:
        line = sys.stdin.readline()
        if not line: raise RuntimeError("service channel ended")
        result = json.loads(line)
        if result["id"] != identity: continue
        if result["outcome"] != "unconfirmed": return result
        time.sleep(.1)
        print(json.dumps(request), flush=True)
def tool(identity, **arguments):
    return call(identity, "use_tool", backend="tools", tool="echo", arguments=arguments)
'''
PROCEDURE = CLIENT + '''
assert tool("procedure-tool", value=3) == {"id":"procedure-tool", "outcome":"ok", "value":{"doubled":6}}
assert tool("procedure-tool", value=3)["value"] == {"doubled":6}
assert tool("procedure-denied", value=3, deny=True)["error"]["code"] == "permission_denied"
assert call("invalid-output", "use_tool", backend="tools", tool="invalid", arguments={})["outcome"] == "failed"
actor = call("start", "start_generator", participant="search")["value"]
for index in range(120):
    state = call("state-" + str(index), "get_program", run_id=actor)["value"]
    if state["status"] == "succeeded" and not state["uncertainty"]: break
    assert state["status"] not in ("failed", "cancelled", "rejected"), state
    time.sleep(.1)
else: raise RuntimeError("Generator did not finish tools")
'''
GENERATOR = CLIENT + '''
assert tool("generator-tool", value=4) == {"id":"generator-tool", "outcome":"ok", "value":{"doubled":8}}
assert tool("generator-tool", value=4)["value"] == {"doubled":8}
assert tool("generator-denied", value=4, deny=True)["error"]["code"] == "permission_denied"
assert call("finish", "finish", candidates=[])["outcome"] == "ok"
'''
ORPHAN = '''
import json, sys, time
json.loads(sys.stdin.readline())
request = {"id":"orphan", "method":"use_tool",
    "params":{"backend":"tools", "tool":"slow", "arguments":{}}}
while True:
    print(json.dumps(request), flush=True)
    reply = json.loads(sys.stdin.readline())
    assert reply["outcome"] == "unconfirmed", reply
    if reply["error"]["code"] == "tool_pending": break
    time.sleep(.1)
'''
PERMISSION = '''
import json, sys
value = json.load(sys.stdin)
print(json.dumps(value["principal"]["role"] in ("procedure", "generator") and
    not (value["service"] == "use_tool" and value["arguments"]["arguments"].get("deny", False))))
'''
TOOL = '''
import json, sys, time
args = json.load(sys.stdin)["arguments"]
if sys.argv[1] == "slow": time.sleep(60)
if sys.argv[1] == "invalid": print("private provider diagnostics; not JSON")
else: print(json.dumps({"doubled": args.get("value", 0) * 2}))
'''


class ControllerLost(BaseException):
    pass


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual tool runner tests")
class ToolRunnerDockerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-tool-runner-"))
        self.store = self.root / "store"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", baseline.IMAGE)
        self.runner = None
        self.addCleanup(baseline.InteractionEvaluationDockerTests.cleanup, self)
        self.functions, self.candidates, self.procedure = baseline.InteractionEvaluationDockerTests.providers(self)
        self.generators = CandidateDockerBackend(self.root / "generators", resource_store=self.store,
                                                image_id=self.image, timeout_seconds=600)
        self.addCleanup(self.cleanup_provider, self.generators)

    def cleanup_provider(self, provider):
        with provider.journal.database() as db:
            submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
        for submission in submissions:
            job = provider.journal.read(submission)
            container = (provider._inspect_container(job) if isinstance(provider, CandidateDockerBackend)
                         else provider._inspect(job["container_id"] or job["name"], job["request"]))
            if container is not None:
                response = provider._command(["container", "rm", "--force", container["Id"]])
                self.assertEqual(response.returncode, 0, response.stderr)

    def source(self, name, code):
        folder = self.root / name
        folder.mkdir()
        (folder / "main.py").write_text(code)
        return freeze_directory(self.store, folder)

    def configure(self, procedure=PROCEDURE):
        tool_source = self.source("tool-code", TOOL)
        self.tools = DockerToolBackend(self.root / "tools", resource_store=self.store, image_id=self.image,
            timeout_seconds=120, meter_execution_count=True, tools={
                name: {"program": {"source": tool_source, "command": ["python3", "main.py", name]},
                       "arguments_schema": {"type": "object"},
                       "result_schema": {"type": "object", "properties": {"doubled": {"type": "number"}},
                                         "required": ["doubled"], "additionalProperties": False}}
                for name in ("echo", "invalid", "slow")})
        self.addCleanup(self.cleanup_provider, self.tools.execution)
        version, self.runtime, _, _ = build_generator_evaluation(self.store, self.generators.binding)
        document = deepcopy(read_definition(self.store, version)["document"])
        generator = deepcopy(read_definition(self.store, document["spec"]["participants"]["search"])["document"])
        generator["spec"] = {"program": {"source": self.source("generator-code", GENERATOR),
                             "command": ["python3", "main.py"], "options_schema": {"type": "null"}}, "options": None}
        generator_ref = register_definition(self.store, generator, artifact_id="tool-generator")["ref"]
        document["spec"].update(participants={"search": generator_ref}, assignments=[],
            procedure={"source": self.source("procedure-code", procedure), "command": ["python3", "main.py"],
                       "options_schema": {"type": "null"}}, procedure_options=None,
            permissions={"source": self.source("permission-code", PERMISSION), "command": ["python3", "main.py"]},
            trials={"search": document["spec"]["trials"]["search"]})
        self.version = register_definition(self.store, document, artifact_id="tool-evaluation")["ref"]
        self.runtime["spec"]["participants"] = {"search": {"generator": "generator"}}
        self.runtime["spec"]["backends"]["tools"] = self.tools.binding(self.store)

    def open(self):
        self.runner = InteractionEvaluationRunner(self.store, self.version, self.runtime, state_dir=self.root / "controller",
            candidate_backend=self.candidates, procedure_backend=self.procedure, function_backend=self.functions,
            generator_backend=self.generators, tool_backends={"tools": self.tools},
            initialization_schema=INITIALIZATION_SCHEMA, run_id="tool-evaluation")

    def finish(self):
        deadline, result = time.monotonic() + 300, None
        while time.monotonic() < deadline:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                return result
            time.sleep(.03)
        self.fail("Tool Evaluation did not seal: " + json.dumps(result["blockers"]) + " workspace=" + str(self.root))

    def test_procedure_generator_tools_replay_original_after_controller_loss(self):
        self.configure()
        self.open()
        submit = self.tools.submit
        def lose_response(submission, request):
            submit(submission, request)
            raise ControllerLost()
        with patch.object(self.tools, "submit", side_effect=lose_response), self.assertRaises(ControllerLost):
            self.finish()
        with self.tools.execution.journal.database() as db:
            original, = db.execute("SELECT submission FROM jobs").fetchall()
        original = self.tools.execution.journal.read(original[0])
        self.runner.close()
        self.open()
        result = self.finish()
        self.assertIsNotNone(result["run"]["sealed_at"])
        with database(self.store) as db:
            requests = [dict(row) for row in db.execute("SELECT * FROM evaluation_requests WHERE method='use_tool'")]
            actors = [dict(row) for row in db.execute("SELECT * FROM evaluation_actors")]
            executions = [dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id=?",
                                                         (self.tools.backend_id,))]
            holds = [dict(row) for row in db.execute("SELECT * FROM evaluation_budget_reservations")]
        self.assertTrue(all(actor["activity_ended_at"] is not None for actor in actors))
        self.assertEqual(len(executions), 3)
        self.assertIn(original["container_id"], [item["backend_execution_id"] for item in executions])
        self.assertEqual(len(holds), 3)
        # Denials never reach a tool provider; output failures remain billed.
        terminals = {item["request_id"]: json.loads(item["terminal_json"]) for item in requests}
        self.assertEqual(terminals["generator-tool"], {"outcome": "ok", "value": {"doubled": 8}})
        self.assertEqual(terminals["procedure-tool"], {"outcome": "ok", "value": {"doubled": 6}})
        self.assertEqual(terminals["invalid-output"]["outcome"], "failed")
        self.assertNotIn("private provider", json.dumps(terminals))
        self.assertEqual([terminals[name]["error"]["code"] for name in ("generator-denied", "procedure-denied")],
                         ["permission_denied", "permission_denied"])
        with self.tools.execution.journal.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 3)
        for execution in executions:
            usage = self.tools.budget_usage(execution["submission_id"])
            self.assertEqual(sum(item["amount"] for item in usage if item["meter"] == EXECUTION_COUNT_METER), 1)

    def test_procedure_exit_cancels_original_tool_and_settles_before_seal(self):
        self.configure(ORPHAN)
        self.open()
        result = self.finish()
        self.assertIsNotNone(result["run"]["sealed_at"])
        with database(self.store) as db:
            execution, = db.execute("SELECT state_json FROM evaluation_executions WHERE backend_id=?",
                                    (self.tools.backend_id,)).fetchall()
        state = json.loads(execution[0])
        self.assertEqual(state["status"], "cancelled")
        self.assertFalse(state["uncertainty"])
