"""Actual Candidate service calls, deferred cancellation, replay and recovery.

The opt-in tests use the real isolated Candidate/Function providers, trusted
procedure process and callback model. The crash wrapper only stops the Core
controller after a native cancellation receipt; it does not fabricate replies.
"""

import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_interaction_evaluation_docker as baseline
from _interaction_real_fixture import build_interactive_job_shop
from interactive_job_shop_fixture import FIXTURE, INITIAL, model_class
from optpilot._evaluation_requests import _read_request
from optpilot._evaluation_store import read_json
from optpilot._experiment_store import database
from optpilot.sdk.candidate import Channel
from optpilot.sdk.candidate_protocol import encode_candidate_envelope


CONTROLLER = r'''
import json,os,sys,time
from pathlib import Path
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot._evaluation_requests import _read_request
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
original_dispatch=runner.coordinator.dispatch
def dispatch(journal_id):
    result=original_dispatch(journal_id)
    with database(store) as db:
        request=_read_request(db,journal_id)
        if request['method']!='cancel_call' or request['parent_journal_id'] is None or request['terminal'] is None:
            return result
        parent=_read_request(db,request['parent_journal_id'])
        if parent['channel']!='candidate_service' or parent['terminal'] is not None:
            return result
        terminal=request['terminal']
        if terminal['outcome']!='ok' or not terminal['value']['accepted'] or terminal['value']['snapshot']['status']!='running':
            raise RuntimeError('Expected a real accepted cancellation with a still-running native call.')
        receipt=parent['progress']['candidate_service']
        permission=dict(db.execute('SELECT * FROM evaluation_computations WHERE computation_id=?',
                                  (receipt['permissions_computation_id'],)).fetchone())
        executions=[dict(row) for row in db.execute('SELECT execution_id,submission_id,backend_execution_id FROM evaluation_executions WHERE backend_id=?',
                                                    (candidates.backend_id,))]
        state={'parent':parent,'native':request,'permission':permission,'execution':executions[0]}
    with open(root/'service-crash.json','w') as stream:
        json.dump(state,stream);stream.flush();os.fsync(stream.fileno())
    os._exit(92)
runner.coordinator.dispatch=dispatch
deadline=time.monotonic()+420
while time.monotonic()<deadline:
    runner.step()
    time.sleep(.03)
raise RuntimeError('Candidate did not reach the accepted native cancellation crash boundary.')
'''


class CandidateServicesFixtureTests(unittest.TestCase):
    def test_candidate_waits_for_confirmed_feedback_and_original_replay_bytes(self):
        # Synthetic Core wire inputs exercise the real SDK and fixture only.
        # Actual process delivery remains covered by the native tests below.
        source = FIXTURE / "service-candidate" / "controller.py"

        def feedback(call, status, *, uncertain=False, result="pending", category="status"):
            return {"type": "call_feedback", "measurement_id": "measurement", "call_id": call,
                    "category": category, "status": status, "uncertainty": uncertain, "result_status": result}

        def query(identity, call, status, result):
            return {"type": "call_query", "query_id": identity, "call_id": call,
                    "status": status, "uncertainty": False, "result_status": result}

        events = [
            {"type": "program_started", "program_run_id": "candidate-run", "role": "candidate", "options": None},
            {"type": "measurement_started", "measurement_id": "measurement", "decisions": ["dispatching", "speed"],
             "context": {"machines": ["M1", "M2"]}},
            *({"type": "observation", "measurement_id": "measurement", "available": True, "decision": "dispatching",
               "observation_id": "observation-" + job, "phase": "initial", "operation": "dispatch",
               "data": {"job": job, "temperature": 21}, "reply_handle": "handle-" + job} for job in ("J17", "J18")),
            {"type": "submission_received", "measurement_id": "measurement", "submission_id": "speed", "call_id": "speed-call"},
            feedback("speed-call", "succeeded", result="available", category="terminal"),
            query("completed-speed", "speed-call", "succeeded", "available"),
            {"type": "submission_received", "measurement_id": "measurement", "submission_id": "dispatch-J18", "call_id": "dispatch-call"},
            feedback("dispatch-call", "submitted"),
            feedback("dispatch-call", "running", uncertain=True),
            feedback("dispatch-call", "running"),
            feedback("dispatch-call", "running"),
            query("before-cancel", "dispatch-call", "running", "pending"),
            {"type": "cancel_received", "cancel_id": "stop-J18", "call_id": "dispatch-call", "accepted": True},
            query("after-cancel", "dispatch-call", "running", "pending"),
            {"type": "measurement_ended", "measurement_id": "measurement", "reason": "procedure"},
        ]
        frames = [encode_candidate_envelope({"message_id": "core-" + str(index), "sequence": index, "payload": payload},
                                           direction="outbound") + b"\n" for index, payload in enumerate(events, 1)]
        # Exact duplicate envelopes traverse stdin twice, but the real SDK
        # still exposes each original message to the application only once.
        wire = frames[:-1] + [frames[-2], frames[-2]] + frames[-1:]
        sent = []

        class TracedInput(io.BytesIO):
            index = 0

            def readline(self, limit):
                self.index += 1
                return super().readline(limit)

        source_input = TracedInput(b"".join(wire))

        class TracedOutput(io.BytesIO):
            def write(self, value):
                sent.append((source_input.index, json.loads(bytes(value))))
                return super().write(value)

        received = []
        output = TracedOutput()
        with tempfile.TemporaryDirectory() as directory:
            class TestChannel(Channel):
                def __init__(self, path, *, stdin=None):
                    super().__init__(Path(directory) / "channel.sqlite3", stdin=source_input if stdin is None else stdin, stdout=output)
                    received.append(self)

            candidate_module = type(sys)("candidate")
            candidate_module.Channel = TestChannel
            stdin = type("Input", (), {"buffer": source_input})()
            with (patch.dict(sys.modules, {"candidate": candidate_module}),
                  patch.dict(os.environ, {"OPTPILOT_CANDIDATE_SDK": "/controlled-test-sdk"}),
                  patch.object(sys, "stdin", stdin), patch.object(sys, "path", list(sys.path))):
                exec(compile(source.read_bytes(), str(source), "exec"), {"__name__": "__main__"})
            self.assertEqual(len(received[0].received(limit=500)), len(events))
        self.assertEqual([item["message_id"] for _, item in sent], ["speed", "query-completed-speed", "dispatch-J18",
            "query-before-cancel", "cancel-J18", "cancel-J18-retry", "query-after-cancel", "resume-original-channel", "dispatch-J17"])
        self.assertEqual([index for index, item in sent if item["message_id"] == "query-before-cancel"], [11])
        self.assertEqual([index for index, item in sent if item["message_id"] == "resume-original-channel"], [15])
        self.assertEqual([index for index, item in sent if item["message_id"] == "dispatch-J17"], [16])
        self.assertEqual(source_input.index, 18)


    def test_dedicated_model_accepts_cancel_then_stops_only_on_next_advance(self):
        # Exercise the real model hook implementation, independently of Core.
        base = model_class()
        model_path = FIXTURE / "service-environment" / "service_model.py"
        spec = importlib.util.spec_from_file_location("service_job_shop_model", model_path)
        module = importlib.util.module_from_spec(spec)
        base_module = type(sys)("model")
        base_module.JobShopModel = base
        base_module.snapshot = base.cancel.__globals__["snapshot"]
        old = sys.modules.get("model")
        try:
            sys.modules["model"] = base_module
            exec(compile(model_path.read_bytes(), str(model_path), "exec"), module.__dict__)
        finally:
            if old is None:
                sys.modules.pop("model", None)
            else:
                sys.modules["model"] = old
        model = module.ServiceJobShopModel()
        state, events = model.initialize(INITIAL, lambda value: None), []
        model.advance(state, {"next_event": True}, events.append)
        call = {"call_id": "dispatch-J18", "operation": "dispatch", "arguments": {"job": "J18", "machine": "M2"}}
        request = {"data": {"job": "J18", "private": "hidden-J18"}}
        self.assertEqual(model.submit(state, call, request, events.append)["status"], "running")
        self.assertEqual(model.cancel(state, call["call_id"], events.append)["status"], "running")
        self.assertEqual(state["calls"][call["call_id"]]["cancel_invocations"], 1)
        self.assertEqual(state["machines"]["M2"]["call"], call["call_id"])
        self.assertEqual(model.advance(state, {"seconds": 20}, events.append)[0]["status"], "cancelled")
        self.assertIsNone(state["machines"]["M2"]["call"])
        self.assertEqual(state["completed"], [])


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "POSIX and OPTPILOT_TEST_DOCKER=1 required for actual Candidate services")
class CandidateServicesEvaluationDockerTests(unittest.TestCase):
    # Reuse only lifecycle helpers. Inheriting the baseline TestCase would also
    # collect and rerun its unrelated long native tests.
    providers = baseline.InteractionEvaluationDockerTests.providers
    open = baseline.InteractionEvaluationDockerTests.open
    finish = baseline.InteractionEvaluationDockerTests.finish
    cleanup = baseline.InteractionEvaluationDockerTests.cleanup

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="optpilot-candidate-services-e2e-"))
        self.store = self.root / "store"
        self.image = os.environ.get("OPTPILOT_TEST_DOCKER_IMAGE", baseline.IMAGE)
        self.runner = None
        self.addCleanup(self.cleanup)
        self.functions, self.candidates, self.procedure = self.providers()
        self.fixture = build_interactive_job_shop(self.store, candidate_backend_binding=self.candidates.binding,
                                                  scenario="candidate-services")
        self.launch = {"evaluation": self.fixture["refs"]["evaluation"], "runtime": self.fixture["runtime"],
                       "initialization_schema": self.fixture["initialization_schema"],
                       "run_id": "real-candidate-services-evaluation", "image": self.image}
        (self.root / "launch.json").write_text(json.dumps(self.launch))

    def assert_service_results(self, result):
        self.assertIsNotNone(result["run"]["sealed_at"])
        self.assertEqual(result["blockers"], [])
        with database(self.store) as db:
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores")]
            calls = {row["submission_id"]: dict(row) for row in db.execute("SELECT * FROM evaluation_calls")}
            services = [_read_request(db, row[0]) for row in db.execute("SELECT journal_id FROM evaluation_requests WHERE channel='candidate_service' ORDER BY rowid")]
            messages = [read_json(db, row[0]) for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE direction='outbound' ORDER BY sequence")]
            outputs = [read_json(db, row[0]) for row in db.execute("SELECT envelope_blob FROM evaluation_program_messages WHERE direction='inbound' ORDER BY sequence")]
            executions = [dict(row) for row in db.execute("SELECT * FROM evaluation_executions WHERE backend_id=?", (self.candidates.backend_id,))]
            actors = [dict(row) for row in db.execute("SELECT * FROM evaluation_actors")]
            measurement = db.execute("SELECT * FROM evaluation_measurements").fetchone()
            permissions = {item["journal_id"]: dict(db.execute("SELECT * FROM evaluation_computations WHERE computation_id=?",
                (item["progress"]["candidate_service"]["permissions_computation_id"],)).fetchone()) for item in services}
            native = {item["journal_id"]: _read_request(db, item["progress"]["candidate_service"]["adapter_journal_id"])
                      for item in services if item["progress"]["candidate_service"]["adapter_journal_id"] is not None}
            for service in services:
                permission = permissions[service["journal_id"]]
                self.assertEqual(read_json(db, permission["output_blob"]), True)
                value = read_json(db, permission["input_blob"])
                self.assertEqual(value["service"], service["method"])
                self.assertEqual(value["arguments"], service["params"])
                self.assertEqual(value["principal"]["participant"], "controller")
                self.assertEqual(value["principal"]["binding"], "controller")
                if service["method"] == "resume":
                    self.assertNotIn("measurement_id", value["principal"])
                else:
                    self.assertEqual(value["principal"]["measurement_id"], measurement["measurement_id"])
        self.assertEqual([item["status"] for item in scores], ["complete"])
        self.assertEqual(scores[0]["value"], {"makespan": 4, "completed": 1})
        self.assertEqual(set(calls), {"speed", "dispatch-J18", "dispatch-J17"})
        self.assertEqual({key: json.loads(call["state_json"])["status"] for key, call in calls.items()},
                         {"speed": "succeeded", "dispatch-J18": "cancelled", "dispatch-J17": "succeeded"})
        self.assertEqual([item["message_id"] for item in outputs], ["speed", "query-completed-speed", "dispatch-J18",
            "query-before-cancel", "cancel-J18", "cancel-J18-retry", "query-after-cancel", "resume-original-channel", "dispatch-J17"])
        queries = {item["payload"]["query_id"]: item["payload"] for item in messages if item["payload"]["type"] == "call_query"}
        self.assertEqual(set(queries), {"completed-speed", "before-cancel", "after-cancel"})
        for identity, message in queries.items():
            self.assertEqual(set(message), {"type", "query_id", "call_id", "status", "uncertainty", "result_status"})
            self.assertFalse(message["uncertainty"])
            self.assertEqual((message["status"], message["result_status"]),
                             ("succeeded", "available") if identity == "completed-speed" else ("running", "pending"))
        cancellation = next(item for item in services if item["method"] == "cancel_call")
        cancel_native = native[cancellation["journal_id"]]
        self.assertEqual(len(services), 5, "A wire retry must retain its original business service journal.")
        self.assertEqual(cancel_native["params"]["cancel_id"], "candidate-cancel:" + cancellation["journal_id"])
        self.assertEqual(cancel_native["terminal"]["value"]["snapshot"]["status"], "running")
        self.assertTrue(cancel_native["terminal"]["value"]["accepted"])
        self.assertEqual([item["payload"] for item in messages if item["payload"]["type"] == "cancel_received"],
                         [{"type": "cancel_received", "cancel_id": "stop-J18", "call_id": calls["dispatch-J18"]["call_id"], "accepted": True}])
        replay = next(item for item in services if item["method"] == "resume")
        progress = replay["progress"]["candidate_service"]["resume"]
        self.assertEqual(progress["cursor"], progress["upper_sequence"])
        self.assertEqual(replay["terminal"]["outcome"], "ok")
        originals = {item["sequence"]: item for item in messages}
        self.assertEqual([item["sequence"] for item in progress["receipts"]], list(range(1, progress["upper_sequence"] + 1)))
        for receipt in progress["receipts"]:
            self.assertEqual(receipt["message_id"], originals[receipt["sequence"]]["message_id"])
        j18_observation = next(item for item in messages if item["payload"]["type"] == "observation" and item["payload"]["data"]["job"] == "J18")
        filtered = next(item for item in progress["receipts"] if item["message_id"] == j18_observation["message_id"])
        self.assertEqual(filtered["phase"], "filtered", "An answered request must not be replayed as current authority.")
        self.assertTrue(any(item["phase"] == "sent" for item in progress["receipts"]))
        from optpilot.candidate_runtime import candidate_replay_id
        with self.candidates.channel.database() as db:
            provider_replays = {row["message_id"]: dict(row) for row in db.execute(
                "SELECT * FROM replays WHERE submission=?", (executions[0]["submission_id"],))}
        self.assertNotIn(j18_observation["message_id"], provider_replays)
        for receipt in progress["receipts"]:
            if receipt["phase"] != "sent":
                continue
            delivered = provider_replays[receipt["message_id"]]
            identity = candidate_replay_id(replay["journal_id"], receipt["message_id"])
            self.assertEqual(delivered["replay_id"], identity)
            self.assertEqual(json.loads(delivered["frame"]), originals[receipt["sequence"]])
            self.assertEqual(json.loads(delivered["receipt"]), {"replay_id": identity,
                "message_id": receipt["message_id"], "sequence": receipt["sequence"], "phase": "sent"})
        encoded = json.dumps(messages)
        for secret in ("hidden-J17", "hidden-J18", '"private"', '"duration"'):
            self.assertNotIn(secret, encoded)
        self.assertEqual(len(executions), 1)
        for role in ("candidate", "procedure"):
            self.assertEqual(json.loads(next(item for item in actors if item["role"] == role)["state_json"])["status"], "succeeded")
        self.assertEqual(measurement["status"], "completed")
        self.assertEqual(result["report"]["rows"][0]["status"], "complete")
        provider_path = self.root / "controller" / "adapter" / "provider" / "callback.sqlite3"
        with sqlite3.connect(provider_path) as db:
            cancellation_rows = db.execute("SELECT cancel_id,call_id,result FROM cancellations WHERE cancel_id=?",
                                           (cancel_native["params"]["cancel_id"],)).fetchall()
            self.assertEqual(len(cancellation_rows), 1)
            self.assertEqual(json.loads(cancellation_rows[0][2]), cancel_native["terminal"]["value"])
            states = [json.loads(row[0]) for row in db.execute("SELECT state FROM models")]
            self.assertEqual(len(states), 1)
            job = states[0]["calls"][calls["dispatch-J18"]["call_id"]]
            self.assertEqual((job["status"], job["cancel_invocations"]), ("cancelled", 1))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 3)
        return {"services": services, "native": native, "permissions": permissions, "execution": executions[0],
                "cancel": cancellation, "cancel_native": cancel_native, "replay": replay, "messages": messages}

    def test_actual_status_cancel_and_replay_complete_without_repeating_effects(self):
        self.open()
        self.assert_service_results(self.finish())

    def test_controller_loss_reuses_original_permission_and_native_cancellation(self):
        child = subprocess.Popen([sys.executable, "-c", CONTROLLER, str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            output, errors = child.communicate(timeout=440)
        except BaseException:
            child.kill()
            child.wait(timeout=10)
            raise
        self.assertEqual(child.returncode, 92, (output, errors, str(self.root)))
        crash = json.loads((self.root / "service-crash.json").read_text())
        self.assertIsNone(crash["parent"]["terminal"])
        self.assertEqual(crash["native"]["terminal"]["value"]["snapshot"]["status"], "running")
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
        facts = self.assert_service_results(self.finish())
        self.assertEqual(facts["cancel"]["journal_id"], crash["parent"]["journal_id"])
        self.assertEqual(facts["permissions"][facts["cancel"]["journal_id"]], crash["permission"])
        for key in ("journal_id", "request_id", "parent_journal_id", "params", "terminal"):
            self.assertEqual(facts["cancel_native"][key], crash["native"][key])
        for key in ("execution_id", "submission_id", "backend_execution_id"):
            self.assertEqual(facts["execution"][key], crash["execution"][key])
