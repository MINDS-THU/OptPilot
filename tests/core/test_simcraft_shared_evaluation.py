"""Opt-in shared SimCraft Evaluation with native Callback and test execution backends."""

import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from optpilot._evaluation_measurements import read_measurement
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_results import read_score
from optpilot._evaluation_usage_allocations import usage_total
from optpilot._experiment_store import database
from optpilot._interaction_runner import InteractionEvaluationRunner
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import read_definition, register_definition
from optpilot.evaluation_ledger_archive import export_shared, restore_shared
from optpilot.evaluation_simulation import evaluation_measurement_playback
from optpilot.procedure_runtime import LocalProcedureBackend
from optpilot.sdk.protocol import decode_json
from test_candidate_execution import ProviderDouble
from test_function_runtime import BackendDouble, raw_output
from test_simcraft_queue_reference import EXAMPLE, SDK_PYTHON


PROCEDURE = """\
from pathlib import Path
import time

from procedure import read, service_channel, state_of, wait_until

start = read()
options = start["options"]
service = service_channel(start["program_run_id"])
session = service("open_system", {"environment": "queue",
    "initial": options["initial"], "events": ["queue_tick"]})
connection = {"connection_id": session["connection_id"]}
deadline = time.monotonic() + 90
if options["creator"]:
    while not Path(options["handoff"]).exists():
        wait_until(deadline, "Peer did not release the queue.")
candidate = service("start_candidate", {"participant": "controller", "task": options["task"],
    "candidate": start["evaluation"]["participants"]["controller"]})
measurement = service("measure", {"request": {**connection, "purpose": "final", "participant": "controller",
    "candidate_run_id": candidate, "instance": options["instance"], "submission_id": options["submission"]}})
while state_of(service, measurement)["status"] != "running":
    wait_until(deadline, "Measurement did not start.")
for tick in options["ticks"]:
    while True:
        if any(request["state"] == "open" for request in service("list_requests", connection)):
            wait_until(deadline, "Candidate did not reply.")
            continue
        boundary = service("advance_system", {**connection, "until": {"next_event": True}})
        if boundary["system_time"] == tick:
            break
        if boundary["system_time"] != tick - 1:
            raise ValueError(boundary)
        wait_until(deadline, "Queue could not advance.")
service("end_measurement", {"measurement_id": measurement, "reason": "procedure"})
while state_of(service, measurement)["status"] != "completed":
    wait_until(deadline, "Measurement did not finish.")
score = service("score", {"measurement_ids": [measurement]})
if score["status"] != "complete":
    raise ValueError(score)
service("close_candidate", {"candidate_run_id": candidate})
closed = service("close_system", {**connection, "action": "terminate" if options["creator"] else "disconnect"})
if closed != {"disconnected": True, "terminated": options["creator"]}:
    raise ValueError(closed)
"""


class QueueCandidate(ProviderDouble):
    """Emit Candidate protocol values when authorized observations are delivered."""

    def __init__(self, binding):
        super().__init__(binding)
        self.handles = []
        self.foreign_handle = None

    def deliver_input(self, submission_id, envelope):
        result = super().deliver_input(submission_id, envelope)
        payload = envelope["payload"]
        if payload["type"] != "observation" or "reply_handle" not in payload:
            return result
        handle = payload["reply_handle"]
        if handle in self.handles or len(self.handles) == 2:
            return result
        self.handles.append(handle)
        if self.foreign_handle is not None:
            self._answer(submission_id, payload["measurement_id"], self.foreign_handle, 2)
            self.foreign_handle = None
        self._answer(submission_id, payload["measurement_id"], handle, 1 + (len(self.handles) - 1) % 2)
        return result

    def _answer(self, candidate, measurement, handle, value):
        sequence = len(self.outputs) + 1
        identity = f"{candidate}:answer:{sequence}"
        self.outputs.append({"message_id": identity, "sequence": sequence, "payload": {
            "type": "submit_value", "submission_id": identity, "measurement_id": measurement,
            "decision": "capacity", "operation": "choose_capacity", "value": value, "reply_handle": handle}})


class QueueFunctions(BackendDouble):
    """Execute the fixed test functions in process through the Core Function runtime."""

    def __init__(self, fixture, functions):
        super().__init__(fixture)
        self.functions = functions

    def submit(self, submission_id, request):
        state = super().submit(submission_id, request)
        invocation = request["input"]
        name, value = invocation["command"][-1], invocation["stdin"]
        if name == "score":
            sample, = value["samples"]
            history = self.functions["source"](sample, "history")
            output = history[-1]["payload"]["data"]
        else:
            output = self.functions[name](value)
        self.output = raw_output(json.dumps(output))
        return state


class MeteredQueueFunctions(QueueFunctions):
    """Explicit test meter for this provider's individual function invocations."""

    meter = "queue_function_invocations"

    def describe(self):
        return {**super().describe(), "meters": {self.meter: {"unit": "invocation", "enforcement": ["hard", "admission"]}}}

    def prepare(self, input, limits):
        prepared = super().prepare(input, [])
        prepared["estimates"] = {self.meter: 1}
        if prepared["ready"] and limits:
            prepared["request"]["limits"] = limits
        return prepared

    def budget_usage(self, submission_id, backend_execution_id=None):
        if submission_id not in self.effects:
            raise ValueError("Unknown original invocation")
        return [{"cost_id": "cost:" + submission_id, "meter": self.meter, "amount": 1, "record_ids": []}]


@unittest.skipUnless(SDK_PYTHON and os.name == "posix", "Set the pinned SimCraft SDK interpreter on a POSIX host.")
class SimCraftSharedEvaluationTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("OPTPILOT_TEST_SIMCRAFT_SERVICE"), "Opt in to local Unix socket tests.")
    def test_external_factory_isolates_two_measurements_and_recovers_lost_replies(self):
        subprocess.run([SDK_PYTHON, str(Path(__file__).resolve()), "_qualify_service"], check=True, timeout=180,
                       env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})

    def test_imported_project_reuses_the_same_task_and_shared_evaluation(self):
        subprocess.run([SDK_PYTHON, str(Path(__file__).resolve()), "_qualify_imported"], check=True, timeout=180,
                       env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})

    def test_one_system_has_two_isolated_measurements_after_lost_callback_reply(self):
        subprocess.run([SDK_PYTHON, str(Path(__file__).resolve()), "_qualify"], check=True, timeout=180,
                       env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})

    def test_real_callback_runner_reserves_and_settles_function_invocations(self):
        subprocess.run([SDK_PYTHON, str(Path(__file__).resolve()), "_qualify_budget"], check=True, timeout=240,
                       env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})


class _SharedQueueQualification(unittest.TestCase):
    def qualify(self, *, budget=False, imported=False, service=False):
        directory = tempfile.TemporaryDirectory(prefix="optpilot-shared-queue-", dir="/tmp" if service else None)
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store = self.store = root / "ledger"
        catalog = runpy.run_path(str(EXAMPLE / "run.py"))
        catalog["scaffold"](root, interactive=True)
        # Only author the fixture. The catalog setup records deployment settings without starting Docker.
        catalog["setup_interactive"](root, "sha256:" + "0" * 64, sys.executable)
        original = json.loads((root / "interactive-registration.json").read_text(encoding="utf-8"))
        if imported:
            from optpilot.simcraft import register_project

            if service:
                from optpilot.simcraft_service import register_service

                native = register_service(root / "simulation", store, root / "factory", name="simcraft-interactive")
                factory = subprocess.Popen(native["service_command"], stdout=subprocess.PIPE, text=True)
                self.addCleanup(self.stop_factory, factory)
                self.assertEqual(factory.stdout.readline().strip(), "ready")
            else:
                native = register_project(root / "simulation", store, name="simcraft-interactive")
            self.assertEqual(native["interface"], original["interface"])
            self.assertNotEqual(native["environment"], original["environment"])
            original["environment"] = native["environment"]
        programs_dir = root / "interactive"
        (programs_dir / "shared_procedure.py").write_text(PROCEDURE, encoding="utf-8")
        programs = freeze_directory(store, programs_dir)
        handoff = root / "peer-closed"

        def document(name):
            return read_definition(store, original[name])["document"]

        def save(name, value):
            return register_definition(store, value, artifact_id="simcraft-shared-test:" + name)["ref"]

        task_doc = document("task")
        del task_doc["spec"]["stop"]
        event_source = task_doc["spec"]["score"]["sources"].pop("latest")
        task_doc["spec"]["score"]["sources"]["history"] = {**event_source, "take": "history"}
        task = save("task", task_doc)
        instance_doc = document("instance")
        instance_doc["spec"]["task"] = task
        instance = save("instance", instance_doc)
        candidate_doc = document("candidate")
        candidate_doc["spec"]["implementations"][0]["task"] = task
        candidate = save("candidate", candidate_doc)

        adapter = {"source": programs, "command": ["python3", "controller.py"], "options_schema": True}
        creator_backend, peer_backend = (QueueCandidate({"adapter": adapter, "config": None, "credentials": {}})
                                         for _ in range(2))
        function_class = MeteredQueueFunctions if budget else QueueFunctions
        functions = function_class(SimpleNamespace(store=store, function=task_doc["spec"]["score"]["compute"]),
                                   runpy.run_path(str(programs_dir / "functions.py")))
        procedure = LocalProcedureBackend(root / "procedure", resource_store=store)
        runtime = catalog["document"]("RuntimeSettings", {"backends": {"candidate": peer_backend.binding(store)},
            "participants": {"controller": {"candidate": "candidate"}}})

        def runner(name, environment, shared_host=None):
            creator = shared_host is None
            evaluation = document("evaluation")
            spec = evaluation["spec"]
            spec.update(instances=[instance], participants={"controller": candidate}, environments={"queue": environment},
                        assignments=[{"participant": "controller", "instances": [instance]}])
            spec["procedure"].update(source=programs, command=[sys.executable, "shared_procedure.py"], options_schema=True)
            if budget:
                spec["budget"]["limits"] = [{"meter": functions.meter, "limit": 256, "enforcement": mode}
                                            for mode in ("hard", "admission")]
            spec["procedure_options"].update(task=task, instance=instance, creator=creator, handoff=str(handoff),
                ticks=[3, 4] if creator else [1, 2], submission="simcraft-shared-measurement:" + name)
            if not creator:
                spec["procedure_options"]["initial"] = None
            run = InteractionEvaluationRunner(store, save(name, evaluation), runtime, state_dir=root / name,
                candidate_backend=creator_backend if creator else peer_backend, procedure_backend=procedure,
                function_backend=functions, initialization_schema=catalog["INITIAL_SCHEMA"], run_id=name,
                shared_host=shared_host)
            self.addCleanup(run.close)
            self.addCleanup(self.cancel_procedure, procedure, run.procedure_submission)
            return run

        creator = runner("creator", original["environment"])

        def opened(_):
            with database(store) as db:
                row = db.execute("SELECT system_id FROM evaluation_connections WHERE evaluation_run_id='creator'").fetchone()
            return None if row is None else row[0]

        system = self.step_until(creator, opened)
        if imported:
            from optpilot.simcraft_service import connect_environment

            peer_environment = connect_environment(store, original["environment"], system, name="simcraft-interactive")
        else:
            connected = document("environment")
            connected["spec"].update(mode="connect", config={"system_id": system})
            peer_environment = save("peer-environment", connected)
        peer = runner("peer", peer_environment, creator.host)
        receive = creator.transport._receive
        replies = []

        def drop_first_reply(raw):
            wire = decode_json(raw)
            with database(store) as db:
                row = db.execute("""SELECT journal_id FROM evaluation_requests WHERE request_id=?
                    AND method='submit_call' AND evaluation_run_id='peer'""", (wire["id"],)).fetchone()
            if row is not None:
                replies.append((row["journal_id"], wire))
                if len(replies) == 1 and wire["outcome"] == "ok":
                    return
            receive(raw)

        with patch.object(creator.transport, "_receive", new=drop_first_reply):
            peer_result = self.step_until(peer, self.when_sealed)
        first, replay, second = replies
        self.assertEqual(first, replay)
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1]["outcome"], "ok")
        journal = lookup_request(store, first[0])
        self.assertEqual(journal["request_id"], first[1]["id"])
        self.assertEqual(journal["terminal"], {key: value for key, value in first[1].items() if key != "id"})

        creator_backend.foreign_handle = peer_backend.handles[0]
        handoff.touch()
        creator_result = self.step_until(creator, self.when_sealed)
        self.assert_evidence(creator.host.provider_id, system, peer_result, creator_result)
        if budget:
            for run in (peer, creator):
                with database(store) as db:
                    reservations = db.execute("""SELECT r.execution_id, r.closed_at, r.closing_blob
                        FROM evaluation_budget_reservations r WHERE evaluation_run_id=?""", (run.run_id,)).fetchall()
                    computations = db.execute("""SELECT COUNT(*) FROM evaluation_computations
                        WHERE evaluation_run_id=? AND json_array_length(attempts_json)=1""", (run.run_id,)).fetchone()[0]
                self.assertGreater(computations, 0)
                self.assertEqual(len(reservations), computations)
                self.assertTrue(all(row["execution_id"] and row["closed_at"] and row["closing_blob"] for row in reservations))
                self.assertEqual(usage_total(store, run.run_id, functions.meter)["amount"], computations)
        # End the public input first so provider EOF wins over owner-loss handling.
        creator.host.process.stdin.close()
        self.assertEqual(creator.host.process.wait(timeout=10), 0)
        provider_db = creator.host.state_dir / "provider" / "callback.sqlite3"
        if service:
            self.assertIsNone(factory.poll())
            self.assertFalse(provider_db.exists())
            provider_db = root / "factory" / "provider" / "callback.sqlite3"
        with sqlite3.connect(provider_db.as_uri() + "?mode=ro", uri=True) as db:
            state, = db.execute("SELECT state FROM models").fetchone()
            state = json.loads(state)
            replies = [s["reply"] for s in state["steps"] if "reply" in s] if imported else state["responses"]
            self.assertEqual(replies, [1, 2, 1, 2])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT state, reason FROM native_requests").fetchall(),
                             [("closed", "answered")] * 4)
        if imported and not service:
            self.assert_playback_archive(root, peer, creator, peer_result, creator_result)

    def assert_playback_archive(self, root, peer, creator, peer_result, creator_result):
        destination = os.environ.get("OPTPILOT_SIMCRAFT_PLAYBACK_DEMO")
        destination = Path(destination).resolve() if destination else root / "playback-demo"
        destination.mkdir(mode=0o700)
        archive = destination / "queue-evaluations.sqlite3"
        project = destination / "Recorded queue"
        project_store = project / ".optpilot" / "experiments"
        project_store.mkdir(parents=True)
        (project / ".optpilot" / "definition-v1").touch()
        with database(self.store) as db:
            versions = {runner.run_id: db.execute(
                "SELECT evaluation_version FROM evaluation_runs WHERE id=?", (runner.run_id,),
            ).fetchone()[0] for runner in (peer, creator)}
        runs = [(version, run_id) for run_id, version in versions.items()]
        metadata = export_shared(self.store, runs, archive, include_private=True)
        restore_shared(archive, project_store / "experiments.sqlite3", sha256=metadata["sha256"])
        payloads = {}
        for runner, state, times in ((peer, peer_result, [1, 2]), (creator, creator_result, [3, 4])):
            assignment, = state["report"]["rows"]
            measurement, = assignment["measurement_ids"]
            kwargs = {"measurement_id": measurement, "revision": state["report"]["revision"]}
            with patch("subprocess.Popen", side_effect=AssertionError("Playback must not start a simulator.")):
                version = versions[runner.run_id]
                saved = evaluation_measurement_playback(self.store, version, runner.run_id, **kwargs)
                restored = evaluation_measurement_playback(project_store, version, runner.run_id, **kwargs)
            self.assertEqual(saved, restored)
            self.assertEqual(saved["status"], "available")
            playback = saved["playback"]
            payloads[runner.run_id] = playback
            self.assertEqual([event["system_time"] for event in playback["events"]], times)
            (destination / f"{runner.run_id}-playback.json").write_text(json.dumps(playback, indent=2) + "\n")
        peer_playback, creator_playback = payloads[peer.run_id], payloads[creator.run_id]
        self.assertEqual(peer_playback["system_id"], creator_playback["system_id"])
        self.assertNotEqual(peer_playback["environment_version"], creator_playback["environment_version"])
        self.assertEqual(peer_playback["scene_environment_version"], creator_playback["environment_version"])
        self.assertNotIn("scene_environment_version", creator_playback)
        (destination / "archive.json").write_text(json.dumps(metadata, indent=2) + "\n")
        if os.environ.get("OPTPILOT_SIMCRAFT_PLAYBACK_DEMO"):
            print(f"Archived queue playback project: {project}", flush=True)

    def step_until(self, run, predicate):
        deadline = time.monotonic() + 80
        while time.monotonic() < deadline:
            state = run.step()
            value = predicate(state)
            if value is not None:
                return value
            time.sleep(.02)
        self.fail(f"{run.run_id} did not reach its expected state: {state['blockers']}")

    @staticmethod
    def when_sealed(state):
        return state if state["run"]["sealed_at"] is not None else None

    @staticmethod
    def cancel_procedure(backend, submission):
        status = backend.inspect(submission)
        identity = status.get("backend_execution_id")
        if identity is not None and status["status"] in {"accepted", "running"}:
            backend.cancel(identity)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and backend.inspect(submission, identity)["status"] in {"accepted", "running"}:
                time.sleep(.03)

    def assert_evidence(self, provider, system, peer, creator):
        with database(self.store) as db:
            connections = {row["evaluation_run_id"]: dict(row) for row in db.execute("""
                SELECT c.*, s.sender_id FROM evaluation_connections c
                JOIN evaluation_callback_stream_connections s USING (connection_id)""")}
            controls = [dict(row) for row in db.execute("SELECT * FROM evaluation_control_assignments")]
            calls = [dict(row) for row in db.execute("""
                SELECT c.*, r.journal_id FROM evaluation_calls c LEFT JOIN evaluation_requests r
                ON r.channel='adapter' AND r.method='submit_call'
                AND json_extract(r.progress_json,'$.call_reconciliation.call_id')=c.call_id ORDER BY c.rowid""")]
            successful_answers = db.execute("""SELECT COUNT(*) FROM evaluation_requests WHERE method='submit_call'
                AND channel='adapter' AND json_extract(terminal_json,'$.value.status')='succeeded'""").fetchone()[0]

        self.assertEqual(set(connections), {"creator", "peer"})
        self.assertEqual({row["system_id"] for row in connections.values()}, {system})
        self.assertEqual({json.loads(row["resolution_json"])["provider_id"] for row in connections.values()}, {provider})
        for field in ("connection_id", "environment_version", "sender_id"):
            self.assertEqual(len({row[field] for row in connections.values()}), 2)
        self.assertIsNone(connections["peer"]["termination_confirmed_at"])
        self.assertLess(connections["peer"]["disconnected_at"], connections["creator"]["termination_confirmed_at"])

        measurements = []
        for state, ticks, expected in ((peer, [1, 2], {"backlog": 3, "completed": 3, "waiting": 8}),
                                       (creator, [3, 4], {"backlog": 0, "completed": 6, "waiting": 10})):
            self.assertEqual(state["blockers"], [])
            row, = state["report"]["rows"]
            self.assertEqual(row["status"], "complete")
            score, = row["scores"]
            identity, = score["measurement_ids"]
            run_id = state["run"]["id"]
            connection = connections[run_id]
            measurement = read_measurement(self.store, identity)
            measurements.append(measurement)
            self.assertEqual(measurement["status"], "completed")
            self.assertEqual(measurement["connection_id"], connection["connection_id"])
            self.assertEqual(measurement["system_id"], system)
            self.assertEqual(score["value"], expected)
            saved = read_score(self.store, score["score_id"])
            self.assertEqual(saved["result"], score)
            sample, = saved["input"]["samples"]
            history = sample["sources"]["history"]["value"]
            self.assertEqual([record["system_time"] for record in history], ticks)
            self.assertEqual({record["sender_id"] for record in history}, {connection["sender_id"]})
            self.assertEqual([record["record_id"] for record in history], measurement["record_ids"])
            self.assertEqual(sample["context"]["interval"], {"start": measurement["start"], "end": measurement["end"]})
            self.assertTrue(all(measurement["start"]["position"] < record["position"] <= measurement["end"]["position"]
                                for record in history))

        self.assertLess(measurements[0]["end"]["position"], measurements[1]["start"]["position"])
        self.assertEqual(len(controls), 2)
        self.assertEqual({row["measurement_id"] for row in controls}, {row["measurement_id"] for row in measurements})
        self.assertEqual({(row["revision"], row["active"]) for row in controls}, {(2, 0)})
        statuses = [json.loads(call["state_json"]) for call in calls]
        self.assertEqual([state["status"] for state in statuses], ["succeeded", "succeeded", "rejected", "succeeded", "succeeded"])
        self.assertEqual(statuses[2]["error"]["code"], "forbidden")
        self.assertIsNone(calls[2]["journal_id"])
        self.assertEqual(successful_answers, 4)
        for measurement, pair in zip(measurements, (calls[:2], calls[-2:])):
            self.assertEqual({call["measurement_id"] for call in pair}, {measurement["measurement_id"]})
            self.assertEqual([json.loads(call["state_json"])["result"] for call in pair], [1, 2])

    def qualify_budget(self):
        self.qualify(budget=True)

    def qualify_imported(self):
        self.qualify(imported=True)

    def qualify_service(self):
        self.qualify(imported=True, service=True)

    def stop_factory(self, factory):
        factory.terminate()
        self.assertEqual(factory.wait(timeout=10), 0)
        factory.stdout.close()


if __name__ == "__main__" and sys.argv[1:] in (["_qualify"], ["_qualify_budget"], ["_qualify_imported"], ["_qualify_service"]):
    result = unittest.TextTestRunner(verbosity=2).run(_SharedQueueQualification(sys.argv[1][1:]))
    sys.exit(0 if result.wasSuccessful() else 1)
