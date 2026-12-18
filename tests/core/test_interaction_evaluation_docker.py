"""Opt-in actual PR06 callback/isolated-Candidate Evaluation and controller recovery."""

import json
from contextlib import nullcontext
from copy import deepcopy
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from _interaction_real_fixture import build_interactive_job_shop
from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"
SHARED_PROCEDURE = """
import json
import sys

def service(number, method, params):
    identity = str(number)
    print(json.dumps({"id": identity, "method": method, "params": params}), flush=True)
    while True:
        result = json.loads(sys.stdin.readline())
        if result["id"] != identity or result["outcome"] == "unconfirmed":
            continue
        if result["outcome"] != "ok":
            raise RuntimeError(str(result))
        return result["value"]

options = json.loads(sys.stdin.readline())["options"]
session = service(1, "open_system", {"environment": "factory", "initial": options["initial"],
    "events": ["temperature", "job_completed"]})
if options["advance"]:
    service(2, "advance_system", {"connection_id": session["connection_id"], "until": {"next_event": True}})
else:
    service(2, "list_requests", {"connection_id": session["connection_id"]})
"""
CONTROLLER = r'''
import json,os,sys,time
from pathlib import Path
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._experiment_store import database
from optpilot.candidate_runtime import CandidateDockerBackend
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.procedure_runtime import LocalProcedureBackend
root=Path(sys.argv[1]); saved=json.loads((root/'launch.json').read_text()); store=root/'store'
functions=DockerExecutionBackend(root/'functions',resource_store=store,image_id=saved['image'],timeout_seconds=20,max_output_bytes=65536)
candidates=CandidateDockerBackend(root/'candidates',resource_store=store,image_id=saved['image'],timeout_seconds=600)
procedure=LocalProcedureBackend(root/'procedure',resource_store=store)
runner=InteractionEvaluationRunner(store,saved['evaluation'],saved['runtime'],state_dir=root/'controller',candidate_backend=candidates,
    procedure_backend=procedure,function_backend=functions,initialization_schema=saved['initialization_schema'],run_id=saved['run_id'])
deadline=time.monotonic()+300
while time.monotonic()<deadline:
    runner.step()
    with database(store) as db:
        outputs=[dict(row) for row in db.execute("SELECT actor_run_id,message_id,sequence FROM evaluation_program_messages WHERE direction='inbound' ORDER BY sequence")]
        executions=[dict(row) for row in db.execute("SELECT execution_id,submission_id,backend_execution_id FROM evaluation_executions WHERE backend_id=?",(candidates.backend_id,))]
        calls=[row[0] for row in db.execute("SELECT call_id FROM evaluation_calls")]
    if len(outputs)>=3 and executions and executions[0]['backend_execution_id']:
        with open(root/'crash.json','w') as stream:
            json.dump({'outputs':outputs,'execution':executions[0],'calls':calls},stream);stream.flush();os.fsync(stream.fileno())
        os._exit(92)
    time.sleep(.03)
raise RuntimeError('Candidate did not reach the durable output crash boundary.')
'''


class InteractionRunnerCleanupTests(unittest.TestCase):
    def cleanup_order(self, ready, *, services_ready=True):
        # Explicit orchestration doubles: no native cancellation or ledger
        # evidence is claimed by these tests of the inherited cleanup order.
        runner = object.__new__(InteractionEvaluationRunner)
        runner.store, runner.run_id = object(), "run"
        runner._owns_host = True
        runner.generators = None
        order = []
        runner.coordinator = SimpleNamespace(coordinator_id="coordinator",
            refresh_advances=lambda: order.append("advance") or ready,
            refresh_candidate_services=lambda: order.append("services") or services_ready,
            refresh_calls=Mock(side_effect=lambda *a, **k: order.append("refresh")),
            adapter_request=Mock(side_effect=lambda *a, **k: order.append("close") or {"journal_id": "close"}),
            dispatch=Mock(return_value={"terminal": None}))
        runner.handlers = SimpleNamespace(tick=lambda: order.append("tick"))

        def execute(sql, params):
            if "FROM evaluation_measurements" in sql:
                return [("measurement",)]
            if "FROM evaluation_candidate_runs" in sql:
                return [("candidate",)]
            if "FROM evaluation_connections" in sql:
                return [{"connection_id": "connection", "system_id": "system", "termination_confirmed_at": None, "disconnected_at": None}]
            return []

        with (patch("optpilot._batch_runner.database", return_value=nullcontext(SimpleNamespace(execute=execute))),
              patch("optpilot._interaction_runner.database", return_value=nullcontext(
                  SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: None)))),
              patch("optpilot._batch_runner.request_measurement_close", side_effect=lambda *a, **k: order.append("measurement")),
              patch("optpilot._batch_runner.begin_candidate_close", side_effect=lambda *a, **k: order.append("candidate"))):
            runner._cleanup("failed")
        return order

    def test_unknown_advance_allows_local_closure_but_defers_physical_connection_cleanup(self):
        self.assertEqual(self.cleanup_order(False), ["measurement", "candidate", "tick", "advance", "services"])

    def test_reconciled_advance_allows_physical_cleanup_after_local_closure(self):
        self.assertEqual(self.cleanup_order(True), ["measurement", "candidate", "tick", "advance", "services", "refresh", "close"])

    def test_pending_candidate_service_defers_physical_cleanup_after_local_closure(self):
        self.assertEqual(self.cleanup_order(True, services_ready=False),
                         ["measurement", "candidate", "tick", "advance", "services"])


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual interactive Evaluation")
class InteractionEvaluationDockerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-interaction-e2e-"))
        self.store = self.root / "store"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", IMAGE)
        self.runner = None
        self.addCleanup(self.cleanup)
        self.functions, self.candidates, self.procedure = self.providers()
        self.fixture = build_interactive_job_shop(self.store, candidate_backend_binding=self.candidates.binding)
        self.launch = {"evaluation": self.fixture["refs"]["evaluation"], "runtime": self.fixture["runtime"],
            "initialization_schema": self.fixture["initialization_schema"], "run_id": "real-interaction-evaluation", "image": self.image}
        (self.root / "launch.json").write_text(json.dumps(self.launch))

    def providers(self):
        return (DockerExecutionBackend(self.root / "functions", resource_store=self.store, image_id=self.image,
                                        timeout_seconds=20, max_output_bytes=65536),
                CandidateDockerBackend(self.root / "candidates", resource_store=self.store, image_id=self.image, timeout_seconds=600),
                LocalProcedureBackend(self.root / "procedure", resource_store=self.store))

    def open(self):
        self.runner = InteractionEvaluationRunner(self.store, self.launch["evaluation"], self.launch["runtime"],
            state_dir=self.root / "controller", candidate_backend=self.candidates, procedure_backend=self.procedure,
            function_backend=self.functions, initialization_schema=self.launch["initialization_schema"], run_id=self.launch["run_id"])
        return self.runner

    def finish(self):
        deadline, result = time.monotonic() + 600, None
        while time.monotonic() < deadline:
            result = self.runner.step()
            if result["run"]["sealed_at"] is not None:
                return result
            time.sleep(.03)
        self.fail("Interactive Evaluation did not seal: " + json.dumps(result["blockers"]) + " workspace=" + str(self.root))

    def test_two_real_evaluations_share_one_callback_model_and_close_independently(self):
        program_dir = self.root / "shared-procedure"
        program_dir.mkdir()
        (program_dir / "procedure.py").write_text(SHARED_PROCEDURE)
        source = freeze_directory(self.store, program_dir)
        original = self.fixture["documents"]["evaluation"]

        def evaluation(label, *, initial, advance, environment):
            doc = deepcopy(original)
            doc["spec"].update(procedure={"source": source, "command": ["python3", "procedure.py"], "options_schema": True},
                               procedure_options={"initial": initial, "advance": advance}, environments={"factory": environment})
            return register_definition(self.store, doc, artifact_id="shared-evaluation-" + label)["ref"]

        initial_environment = original["spec"]["environments"]["factory"]
        self.launch["evaluation"] = evaluation("creator", initial=original["spec"]["procedure_options"]["initial"],
                                               advance=False, environment=initial_environment)
        owner = self.open()
        deadline = time.monotonic() + 180
        original_connection = None
        while time.monotonic() < deadline:
            owner.step()
            with database(self.store) as db:
                row = db.execute("SELECT * FROM evaluation_connections WHERE evaluation_run_id=?", (owner.run_id,)).fetchone()
            if row is not None:
                original_connection = dict(row)
                break
            time.sleep(.05)
        self.assertIsNotNone(original_connection, "Creator did not open the actual callback system")
        self.assertIsNone(original_connection["termination_confirmed_at"])
        system_id = original_connection["system_id"]
        env = read_definition(self.store, initial_environment)["document"]
        env["spec"].update(mode="connect", config={"system_id": system_id})
        env_ref = register_definition(self.store, env, artifact_id="shared-connect")["ref"]
        peer_ref = evaluation("peer", initial=None, advance=True, environment=env_ref)
        peer = InteractionEvaluationRunner(self.store, peer_ref, self.launch["runtime"], state_dir=self.root / "peer",
            candidate_backend=self.candidates, procedure_backend=self.procedure, function_backend=self.functions,
            initialization_schema=self.launch["initialization_schema"], run_id="peer", shared_host=owner.host)
        self.addCleanup(peer.close)
        deadline = time.monotonic() + 240
        state = None
        while time.monotonic() < deadline:
            state = peer.step()
            if state["run"]["sealed_at"] is not None:
                break
            time.sleep(.05)
        self.assertIsNotNone(state["run"]["sealed_at"], state["blockers"])
        with database(self.store) as db:
            connections = [dict(row) for row in db.execute("SELECT * FROM evaluation_connections ORDER BY opened_at")]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_systems").fetchone()[0], 1)
            advance = db.execute("""SELECT progress_json FROM evaluation_requests
                WHERE channel='adapter' AND method='advance' AND evaluation_run_id='peer'""").fetchone()
        self.assertEqual(len(connections), 2)
        self.assertEqual([row["system_id"] for row in connections], [system_id, system_id])
        self.assertIsNotNone(connections[1]["disconnected_at"])
        self.assertIsNone(connections[1]["termination_confirmed_at"])
        self.assertIsNone(connections[0]["termination_confirmed_at"])
        self.assertIn("system_advance", json.loads(advance[0]))
        peer.close()
        self.assertIsNotNone(self.finish()["run"]["sealed_at"])
        with database(self.store) as db:
            streams = [dict(row) for row in db.execute("""SELECT s.* FROM evaluation_callback_stream_connections c
                JOIN evaluation_message_streams s ON s.sender_id=c.sender_id ORDER BY s.registered_at""")]
            polls = [json.loads(row[0])["callback_sources"] for row in db.execute("""SELECT progress_json
                FROM evaluation_requests WHERE method='poll' AND json_type(progress_json,'$.callback_sources')='object'""")]
        self.assertEqual(len(streams), 2)
        self.assertEqual({row["environment_version"] for row in streams}, {initial_environment, env_ref})
        self.assertEqual(len({row["sender_id"] for row in streams}), 2)
        sources = {}
        for poll in polls:
            connection = poll["metadata"]["connection_id"]
            for entry in poll["metadata"]["messages"]:
                if entry["source"] is not None:
                    source_id = entry["source"]["source_id"]
                    sources.setdefault(source_id, {})[connection] = entry
        shared = [copies for copies in sources.values() if len(copies) == 2]
        self.assertTrue(shared, "Both streams must retain the association with the same actual native callbacks.")
        for copies in shared:
            first, second = copies.values()
            self.assertNotEqual(first["message_id"], second["message_id"])
            self.assertEqual(first["source"], second["source"])

    def assert_results(self, result):
        self.assertIsNotNone(result["run"]["sealed_at"])
        self.assertEqual(result["blockers"], [])
        with database(self.store) as db:
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]
            calls = [dict(row) for row in db.execute("SELECT * FROM evaluation_calls ORDER BY rowid")]
            actors = [dict(row) for row in db.execute("SELECT * FROM evaluation_actors ORDER BY rowid")]
            messages = [read_json(db, row[0]) for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE direction='outbound' ORDER BY sequence")]
            outputs = [read_json(db, row[0]) for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE direction='inbound' ORDER BY sequence")]
            requests = [dict(row) for row in db.execute("SELECT * FROM evaluation_system_requests ORDER BY request_id")]
            records = {row["record_id"]: dict(row) for row in db.execute("SELECT * FROM evaluation_message_records")}
            projections = [dict(row) for row in db.execute("SELECT * FROM evaluation_computations WHERE purpose='decision_observe'")]
            candidate_executions = [dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id=?", (self.candidates.backend_id,))]
            measurement = db.execute("SELECT * FROM evaluation_measurements").fetchone()
            for projection in projections:
                value = read_json(db, projection["input_blob"])
                request = value["sources"]["request"]["value"]
                row = next(item for item in requests if item["request_id"] == "dispatch:" + request["job"])
                self.assertEqual(value["context"]["read_at"]["position"], records[row["original_record_id"]]["position"])
        self.assertEqual([item["status"] for item in scores], ["complete"])
        self.assertEqual(len(projections), 2)
        self.assertEqual(scores[0]["value"], {"makespan": 4, "completed": 2})
        self.assertEqual(len(calls), 3)
        self.assertEqual([read["payload"]["submission_id"] for read in outputs], ["speed", "dispatch-J18", "dispatch-J17"])
        states = [json.loads(call["state_json"]) for call in calls]
        self.assertTrue(all(state["status"] == "succeeded" and not state["uncertainty"] for state in states))
        dispatch = [state["result"] for state in states if "job" in state.get("result", {})]
        self.assertEqual({item["job"]: item["end"] for item in dispatch}, {"J18": 3, "J17": 4})
        observations = [item["payload"] for item in messages if item["payload"]["type"] == "observation"]
        self.assertEqual({item["data"]["job"]: item["data"]["temperature"] for item in observations}, {"J17": 21, "J18": 22})
        self.assertTrue(all(item["available"] for item in observations))
        encoded = json.dumps(messages)
        self.assertNotIn("hidden-J17", encoded)
        self.assertNotIn("hidden-J18", encoded)
        self.assertNotIn('"private"', encoded)
        self.assertTrue(all(item["state"] == "closed" and item["reason"] == "answered" for item in requests))
        self.assertEqual(len(candidate_executions), 1)
        candidate_actor = next(item for item in actors if item["role"] == "candidate")
        self.assertEqual(json.loads(candidate_actor["state_json"])["status"], "succeeded")
        self.assertEqual(json.loads(next(item for item in actors if item["role"] == "procedure")["state_json"])["status"], "succeeded")
        self.assertEqual(measurement["status"], "completed")
        uses = read_measurement(self.store, measurement["measurement_id"])["execution_use"]
        self.assertTrue(uses)
        self.assertTrue(all("end" in use for use in uses))
        self.assertEqual(result["report"]["rows"][0]["status"], "complete")
        return {"candidate_execution": candidate_executions[0], "outputs": outputs, "calls": calls}

    def test_real_callback_requests_projected_program_and_proactive_call_complete(self):
        self.open()
        self.assert_results(self.finish())

    def test_controller_process_exit_recovers_same_candidate_and_original_submissions(self):
        child = subprocess.Popen([sys.executable, "-c", CONTROLLER, str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            output, errors = child.communicate(timeout=320)
        except BaseException:
            child.kill()
            child.wait(timeout=10)
            raise
        self.assertEqual(child.returncode, 92, (output, errors, str(self.root)))
        crash = json.loads((self.root / "crash.json").read_text())
        self.functions, self.candidates, self.procedure = self.providers()
        deadline = time.monotonic() + 10
        while True:
            try:
                self.open()
                break
            except ValueError as error:
                if not isinstance(error.__cause__, BlockingIOError) or time.monotonic() >= deadline:
                    raise
                time.sleep(.03)
        facts = self.assert_results(self.finish())
        for key in ("execution_id", "submission_id", "backend_execution_id"):
            self.assertEqual(facts["candidate_execution"][key], crash["execution"][key])
        self.assertEqual([item["message_id"] for item in facts["outputs"]], [item["message_id"] for item in crash["outputs"]])
        self.assertTrue(set(crash["calls"]).issubset({item["call_id"] for item in facts["calls"]}))

    def cleanup(self):
        if self.runner is not None:
            self.runner.close()
        if self.store.exists() and hasattr(self, "procedure"):
            with database(self.store) as db:
                rows = [dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id=?", (self.procedure.backend_id,))]
            for row in rows:
                native = row["backend_execution_id"]
                if native is None:
                    native = self.procedure.inspect(row["submission_id"]).get("backend_execution_id")
                if native:
                    self.procedure.cancel(native)
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        state = self.procedure.inspect(row["submission_id"], native)
                        if state["status"] in ("succeeded", "failed", "cancelled", "rejected") and not state["uncertainty"]:
                            break
                        time.sleep(.03)
        for backend in (getattr(self, "functions", None), getattr(self, "candidates", None)):
            if backend is None:
                continue
            with backend.journal.database() as db:
                submissions = [row[0] for row in db.execute("SELECT submission FROM jobs")]
            for submission in submissions:
                job = backend.journal.read(submission)
                try:
                    container = (backend._inspect_container(job) if isinstance(backend, CandidateDockerBackend)
                                 else backend._inspect(job["container_id"] or job["name"], job["request"]))
                except (OSError, ValueError):
                    continue
                result = backend._command(["container", "rm", "--force", container["Id"]])
                self.assertEqual(result.returncode, 0, result.stderr)
        if os.environ.get("OPTPILOT_KEEP_INTERACTION_TESTS") != "1":
            for directory, _, _ in os.walk(self.root, followlinks=False):
                os.chmod(directory, 0o755, follow_symlinks=False)
            shutil.rmtree(self.root)
