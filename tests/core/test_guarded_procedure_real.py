"""Opt-in native Procedure experiment. M2 and VM clock gates stay closed."""

from contextlib import contextmanager, ExitStack
from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_docker_execution_deadline_real as native
import test_evaluation_guarded_batch_real as batch
from optpilot._batch_runner import BatchEvaluationRunner
from optpilot._docker_execution_host_guard import _verify_target
from optpilot._docker_execution_procedure_host import GuardedProcedureHost
from optpilot._evaluation_execution_deadlines import hard_terminal
from optpilot._evaluation_executions import read_execution
from optpilot._evaluation_requests import lookup_request
from optpilot._evaluation_wall_time import read_wall_time
from optpilot._evaluation_lifecycle import evaluation_close_blockers
from optpilot._experiment_store import database, read_database
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import read_evaluation


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1"
                     and os.environ.get("OPTPILOT_TEST_GUARDED_BATCH") == "1", "opt-in native Procedure experiment")
class GuardedProcedureTests(unittest.TestCase):
    metered = False
    configure = batch.GuardedBatchTests.configure
    open = batch.GuardedBatchTests.open
    finish = batch.GuardedBatchTests.finish
    assert_actual_results = batch.GuardedBatchTests.assert_actual_results
    daemon_clock = batch.GuardedBatchTests.daemon_clock
    _only_known_gate = batch.GuardedBatchTests._only_known_gate

    def setUp(self):
        batch.GuardedBatchTests.setUp(self)
        self.isolated = DockerExecutionBackend(self.root / "native-procedure", resource_store=self.store,
            image_id=self.image, hard_wall_time=True, native_engine_reads=True, timeout_seconds=180)
        self.procedure = GuardedProcedureHost(self.isolated)

    def cleanup(self):
        if self.runner is not None:
            self.runner.close()
        try:
            native.RealHardDeadlineTests.cleanup(self)
        finally:
            if hasattr(self, "isolated"):
                self.backend = self.isolated
                native.RealHardDeadlineTests.cleanup(self)

    @contextmanager
    def experiment(self, seconds):
        document = self.fixture["documents"]["evaluation"]
        for limit, duration in zip(document["spec"]["budget"]["limits"], [seconds, 105, 155]):
            limit["limit"] = duration
        self.launch["evaluation"] = register_definition(self.store, document, artifact_id="isolated-procedure")["ref"]
        with self.assertRaisesRegex(ValueError, "M2 does not enforce this budget limit"):
            self.open()
        self.assertEqual(self.procedure.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        clock = self.daemon_clock()
        with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=clock), patch.object(
                self.isolated, "_qualified_hard_clock_basis", return_value=clock), patch(
                "optpilot._batch_runner.require_batch_support", self._only_known_gate):
            self.open()
            self.submission = self.runner.procedure_submission
            self.execution_id = self.runner.procedure_execution_id
            self.deadline = read_wall_time(self.store, self.runner.run_id)["deadlines"]["hard"]
            self.job = self.isolated.journal.read(self.submission)
            self.identity = self.job["container_id"]
            self.assertRegex(self.identity, "^[0-9a-f]{64}$")
            self.assertEqual(self.job["request"]["hard_deadline"], self.deadline)
            self.assertEqual(self.job["request"]["procedure_channel"], "isolated-stdio.v1")
            # Docker Desktop can give concurrently active containers distinct
            # time namespace IDs. Probe again with the Procedure actually live.
            # Every worker must still verify the supplied basis before launch.
            worker_clock = self.daemon_clock()
            self.assertEqual(clock["boot_id"], worker_clock["boot_id"])
            self.clocks = [basis["time_namespace"] for basis in (clock, worker_clock)]
            print(json.dumps({"time_namespaces": self.clocks}), flush=True)
            with patch.object(self.backend, "_qualified_hard_clock_basis", return_value=worker_clock):
                yield

    def reopen(self):
        self.procedure = GuardedProcedureHost(self.isolated)
        self.open()
        self.assertEqual(self.submission, self.runner.procedure_submission)
        self.assertEqual(self.execution_id, self.runner.procedure_execution_id)
        self.assertEqual(self.deadline, read_wall_time(self.store, self.runner.run_id)["deadlines"]["hard"])
        self.assertEqual(self.identity, self.isolated.journal.read(self.submission)["container_id"])

    def evidence(self, result, expected):
        saved = read_execution(self.store, self.execution_id)
        self.assertEqual(saved["state"]["status"], expected)
        self.assertTrue(hard_terminal(saved))
        terminal = saved["state"]["native"]
        self.assertTrue(terminal["hard_stop"]["on_time"])
        self.assertEqual(terminal["state"]["Pid"], 0)
        self.assertEqual(terminal["restart_count"], 0)
        job = self.isolated.journal.read(self.submission)
        self.assertEqual(job["host_release_intent"]["container_id"], self.identity)
        self.assertEqual(job["host_release_intent"]["deadline"], self.deadline)
        with self.isolated.journal.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM evidence WHERE kind='host_release_intent'").fetchone()[0], 1)
        with database(self.store) as db:
            scores = [json.loads(row[0]) for row in db.execute("SELECT result_json FROM evaluation_scores ORDER BY accepted_order")]
            services = [row[0] for row in db.execute("SELECT method FROM evaluation_requests WHERE channel='service' ORDER BY rowid")]
            workers = [read_execution(self.store, row[0]) for row in db.execute(
                "SELECT execution_id FROM evaluation_executions WHERE backend_id=?", (self.backend.backend_id,))]
        self.assertTrue(all(hard_terminal(worker) for worker in workers))
        self.assertTrue(all(worker["request"]["hard_deadline"] <= self.deadline for worker in workers))
        self.assertEqual(result["blockers"], [])
        return {"mechanism_only": True, "production_refused": True, "substituted_vm_clock": True,
                "deadline": self.deadline, "procedure": self.identity, "native": terminal, "status": expected,
                "sealed": result["run"]["sealed_at"], "workers": [w["backend_execution_id"] for w in workers],
                "services": services, "scores": scores, "release_intents": 1}

    def test_paused_detached_descendant(self):
        # The marker is written by the live descendant in its own new session.
        code = """import json,os,signal,subprocess,sys,time
start=json.loads(sys.stdin.readline())
assert start['role']=='procedure' and os.getuid()==65532 and not os.path.exists('/var/run/docker.sock')
subprocess.Popen([sys.executable,'-c', '''
import json,os,signal,time
signal.signal(signal.SIGTERM,signal.SIG_IGN)
assert os.getpid()==os.getsid(0) and os.getppid()!=1
with open('/work/blocked','x') as f:
    json.dump([os.getppid(),os.getpid(),os.getsid(0),os.getuid()],f)
time.sleep(90)
'''], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(90)
"""
        self.fixture["documents"]["evaluation"]["spec"]["procedure"]["command"] = ["python", "-c", code]
        with self.experiment(16):
            self.runner.close()
            deadline = self.deadline
            while time.time() < deadline - 5:
                job = self.isolated.journal.read(self.submission)
                current = self.isolated._inspect(self.identity, self.job["request"])
                if "host_release_intent" in job and _verify_target(current, job):
                    marker = self.isolated._command(["container", "exec", "--user", "65532:65532",
                                                     self.identity, "/bin/cat", "/work/blocked"])
                    if marker.returncode == 0:
                        descendant = json.loads(marker.stdout)
                        break
                time.sleep(.1)
            else:
                self.fail(str(current["State"]))
            self.assertEqual(descendant[1], descendant[2])
            self.assertEqual(descendant[3], 65532)
            self.assertNotEqual(descendant[0], descendant[1])
            self.assertTrue(_verify_target(self.isolated._inspect(self.identity, self.job["request"]), job))
            pause = self.isolated._command(["container", "pause", self.identity])
            self.assertEqual(pause.returncode, 0, pause.stderr)
            paused = self.isolated._inspect(self.identity, self.job["request"])["State"]
            self.assertTrue(paused["Paused"])
            # No controller polling or cancellation until after the *original*
            # deadline. The paused PID 1 cannot run its local alarm either.
            time.sleep(max(0, deadline + .25 - time.time()))
            after = self.isolated._inspect(self.identity, self.job["request"])["State"]
            self.assertEqual(after["Status"], "exited")
            self.assertEqual(after["Pid"], 0)
            self.assertEqual(after["StartedAt"], paused["StartedAt"])
            original = read_wall_time(self.store, self.runner.run_id)
            self.assertIsNotNone(original["evaluation_sealed_at"], "No settlement before controller recovery")
            self.assertLess(original["evaluation_sealed_at"], deadline)
            before = read_execution(self.store, self.execution_id)
            self.reopen()
            result = self.finish()
            self.assertEqual(read_execution(self.store, self.execution_id), before)
            self.assertEqual(read_wall_time(self.store, self.runner.run_id), original)
        record = self.evidence(result, "failed")
        self.assertEqual(record["scores"], [])
        self.assertEqual(record["workers"], [])
        print(json.dumps({**record, "paused": paused, "detached_child": descendant}), flush=True)

    def test_controller_exits_after_confirmed_service_effects(self):
        """Lose the entire controller process after real, acknowledged effects."""
        print(json.dumps(self.exercise_controller_loss()), flush=True)

    def exercise_controller_loss(self, *, leave_open=False, pause_until_stop=False, running_call=False):
        code = """from procedure import read, service
import os
import time
start = read()
assert start["role"] == "procedure"
opened = service("open1", "open_system", {"environment":"job_shop", "initial":start["options"]["initial"], "events":[]})
"""
        document = self.fixture["documents"]["evaluation"]
        if running_call:
            self.assertTrue(leave_open)
            env = self.fixture["documents"]["environment"]
            # Run the original scheduling workload, blocking at the first real
            # dispatch decision. Only the test worker has this fault injection.
            env["spec"]["config"]["worker_command"] = ["python", "-c", """import time,worker
score = worker.weighted_dispatch_score
def slow(weights):
    evaluate = score(weights)
    def first(*args, **kwargs):
        value = evaluate(*args, **kwargs)
        open("/work/decision", "x").close()
        time.sleep(120)
        return value
    return first
worker.weighted_dispatch_score = slow
worker.main()
"""]
            document["spec"]["environments"]["job_shop"] = register_definition(
                self.store, env, artifact_id="delayed-dispatch")["ref"]
            code += """import json
actor = "shortest_first"
candidate = service("candidate", "start_candidate", {"participant":actor,
    "candidate":start["evaluation"]["participants"][actor], "task":start["options"]["task"]})
print(json.dumps({"id":"measure1", "method":"measure", "params":{"request":{
    "submission_id":"one-real-call", "participant":actor, "purpose":"final", "candidate_run_id":candidate,
    "instance":start["options"]["instance"], "connection_id":opened["connection_id"]}}}), flush=True)
while True:
    reply = read()
    if reply["id"] == "measure1":
        assert reply["outcome"] == "unconfirmed"
        break
"""
        if leave_open:
            code += """open("/work/confirmed", "x").close()
while not os.path.exists("/work/fault"):
    time.sleep(.05)
raise SystemExit(19)
"""
        else:
            code += """
closed = service("close1", "close_system", {"connection_id":opened["connection_id"], "action":"terminate"})
assert closed["terminated"] and closed["disconnected"]
open("/work/confirmed", "x").close()
time.sleep(90)
"""
        document["spec"]["procedure"]["command"] = ["python", "-c", code]
        for limit, duration in zip(document["spec"]["budget"]["limits"], [60 if running_call else 35, 105, 155]):
            limit["limit"] = duration
        self.launch["evaluation"] = register_definition(self.store, document, artifact_id="abrupt-controller")["ref"]
        with self.assertRaisesRegex(ValueError, "M2 does not enforce this budget limit"):
            self.open()
        self.assertEqual(self.procedure.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        cfg = self.root / "controller-test.json"
        methods = ["open_system"] if leave_open else ["open_system", "close_system"]
        if running_call:
            methods += ["start_candidate", "measure"]
        settings = {"backend": self.backend.config, "isolated": self.isolated.config, "launch": self.launch, "methods": methods}
        if hasattr(self, "deployment"):
            settings.update(adapter=self.adapter.config, dependencies=self.deployment.dependencies)
        cfg.write_text(json.dumps(settings))
        # No inherited pipes: descendants must not hold the parent open.
        script = "from test_guarded_procedure_real import _abrupt_controller; _abrupt_controller()"
        with (self.root / "controller.log").open("w+") as output:
            child = subprocess.Popen([sys.executable, "-B", "-c", script, str(cfg)],
                stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                env={**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parent),
                    str(Path(__file__).resolve().parents[2] / "src")])})
            with child:
                try:
                    child.wait(timeout=75 if running_call else 55)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise
            lost_at = time.time()
            output.seek(0)
            self.assertEqual(child.returncode, 37, output.read()[-1600:])
        self.assertIsNone(self.runner)
        run_id = self.launch["run_id"]
        checkpoint = json.loads((self.root / "observed.json").read_bytes())
        self.assertEqual(checkpoint["pid"], child.pid)
        self.submission = checkpoint["submission"]
        self.execution_id = checkpoint["execution"]
        self.identity = checkpoint["container"]
        self.deadline = checkpoint["deadline"]
        self.assertLess(lost_at, self.deadline - 3)
        job = self.isolated.journal.read(self.submission)
        self.assertTrue(_verify_target(self.isolated._inspect(self.identity, job["request"]), job))
        if leave_open:
            with read_database(self.store) as db:
                active, = db.execute("SELECT disconnected_at,termination_confirmed_at FROM evaluation_connections")
                self.assertEqual(tuple(active), (None, None))
        if leave_open and not pause_until_stop:
            if running_call:
                self.assertEqual(_active_decision(self), checkpoint["worker"])
                self.assertIsNotNone(checkpoint["worker"])
                original = lookup_request(self.store, checkpoint["inspection"])
                self.assertEqual(original["terminal"]["outcome"], "ok")
                self.assertNotIn("call_reconciliation", original["progress"])
            fault = self.isolated._command(["container", "exec", "--user", "65532:65532",
                                            self.identity, "/usr/bin/touch", "/work/fault"])
            self.assertEqual(fault.returncode, 0, fault.stderr)
        else:
            paused = self.isolated._command(["container", "pause", self.identity])
            self.assertEqual(paused.returncode, 0, paused.stderr)
            self.assertTrue(self.isolated._inspect(self.identity, job["request"])["State"]["Paused"])
        # Observe an actual committed seal before the deadline, independently
        # of the timestamp sampled inside the writer. No controller recovery.
        while time.time() < self.deadline:
            with read_database(self.store) as db:
                row = db.execute("SELECT activity_ended_at,sealed_at FROM evaluation_runs WHERE id=?",
                                 (run_id,)).fetchone()
                if row["sealed_at"] is not None:
                    observed = time.time()
                    break
            time.sleep(.08)
        else:
            if leave_open and pause_until_stop:
                self.assertIsNone(row["activity_ended_at"])
                return {**checkpoint, "exit_observed_at": lost_at, "controller_exit": child.returncode,
                        "paused_after_exit": True, "sealed": row["sealed_at"], "observed_at": time.time()}
            self.fail(f"No committed settlement before the original deadline: {evaluation_close_blockers(self.store, run_id)}")
        self.assertFalse(leave_open and pause_until_stop, "Native stops alone cannot prove an open system closed")
        self.assertLess(lost_at, row["activity_ended_at"])
        self.assertLessEqual(row["activity_ended_at"], row["sealed_at"])
        self.assertLessEqual(row["sealed_at"], observed)
        self.assertLess(observed, self.deadline)
        result = {"run": read_evaluation(self.store, run_id),
                  "blockers": evaluation_close_blockers(self.store, run_id)}
        self.assertEqual(result["run"]["sealed_at"], row["sealed_at"])
        record = self.evidence(result, "failed")
        self.assertEqual(record["scores"], [])
        self.assertEqual(record["services"], methods)
        self.assertTrue(record["workers"])
        if running_call:
            applied = lookup_request(self.store, checkpoint["inspection"])
            self.assertEqual(original["terminal"], applied["terminal"])
            self.assertEqual(original["progress"]["adapter_transport"], applied["progress"]["adapter_transport"])
            observation, = applied["progress"]["call_reconciliation"]["observations"]
            self.assertTrue(observation["valid"])
            self.assertLess(original["terminal_at"], lost_at)
            self.assertLess(lost_at, observation["applied_at"])
            record["inspection"] = {"id": checkpoint["inspection"], "received": original["terminal_at"],
                                    "applied": observation["applied_at"]}
        return {**record, "controller_exit": child.returncode, "controller_pid": child.pid, "active_worker": checkpoint["worker"],
                "exit_observed_at": lost_at, "committed_seal_observed_at": observed,
                "activity_ended_at": row["activity_ended_at"], "paused_after_exit": not leave_open,
                "time_namespaces": checkpoint["time_namespaces"], "adapter_execution": checkpoint["adapter_execution"]}

    def test_actual_job_shop_reopens_original_procedure(self):
        with self.experiment(140):
            self.runner.close()
            self.reopen()
            result = self.finish()
        execution = read_execution(self.store, self.execution_id)
        if execution["state"]["status"] != "succeeded":
            with database(self.store) as db:
                last = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? "
                                  "ORDER BY rowid DESC LIMIT 1", (self.backend.backend_id,)).fetchone()
                if last is not None:
                    work = read_execution(self.store, last[0])
                    print(str({"state": work["state"], "value": work["result"]["value"]})[:1500], flush=True)
                    identity = work["backend_execution_id"]
                    if identity:
                        current = self.backend._inspect(identity, work["request"])
                        self.assertEqual(current["Id"], identity)
                        logs = self.backend._command(["container", "logs", identity])
                        print(str({"stderr": logs.stderr[:500], "command": work["input"]["command"][:2]}), flush=True)
            with self.procedure.store.database() as db:
                replies = [row[0][:300] for row in db.execute(
                    "SELECT reply FROM requests WHERE terminal=1 ORDER BY sequence DESC LIMIT 2")]
            self.fail(str({"result": execution["result"]["value"], "native": execution["state"]["native"],
                           "latest_replies": replies})[:2200])
        self.assert_actual_results(result)
        self.assertLess(result["run"]["sealed_at"], self.deadline)
        print(json.dumps(self.evidence(result, "succeeded")), flush=True)


def _active_decision(case):
    with read_database(case.store) as db:
        row = db.execute("""SELECT execution_id FROM evaluation_executions
            WHERE submission_id LIKE 'batch:%' AND json_extract(state_json,'$.status')='running'""").fetchone()
    if row is None:
        return None
    original = read_execution(case.store, row[0])
    job = case.backend.journal.read(original["submission_id"])
    identity = original["backend_execution_id"]
    if ("host_release_intent" not in job or identity != job["container_id"]
            or not _verify_target(case.backend._inspect(identity, job["request"]), job)):
        return None
    marker = case.backend._command(["container", "exec", "--user", "65532:65532",
                                   identity, "/usr/bin/test", "-f", "/work/decision"])
    if marker.returncode == 0:
        return {"execution_id": row[0], "container": identity, "started": job["native"]["State"]["StartedAt"]}


def _abrupt_controller():
    """Run only as the subprocess of the explicit Docker fault experiment."""
    if os.environ.get("OPTPILOT_TEST_DOCKER") != "1" or os.environ.get("OPTPILOT_TEST_GUARDED_BATCH") != "1":
        raise RuntimeError("Opt-in native controller test only.")
    cfg = Path(sys.argv[1])
    settings = json.loads(cfg.read_bytes())
    case = GuardedProcedureTests("test_controller_exits_after_confirmed_service_effects")
    case.root, case.launch = cfg.parent, settings["launch"]
    case.store = case.root / "store"
    case.backend = case.functions = DockerExecutionBackend(**settings["backend"])
    case.isolated = DockerExecutionBackend(**settings["isolated"])
    case.procedure = GuardedProcedureHost(case.isolated)
    providers = {"procedure": case.isolated, "worker": case.backend}
    deployment = None
    if "adapter" in settings:
        from optpilot._guarded_batch_adapter import GuardedAdapterDeployment

        providers["adapter"] = DockerExecutionBackend(**settings["adapter"])
        deployment = GuardedAdapterDeployment(providers["adapter"], settings["dependencies"])
    clocks = {}

    @lru_cache(maxsize=3)
    def probe(name):
        basis = case.daemon_clock()
        if clocks:
            case.assertEqual(basis["boot_id"], next(iter(clocks.values()))["boot_id"])
        clocks[name] = basis
        return basis

    with ExitStack() as stack:
        for name, provider in providers.items():
            stack.enter_context(patch.object(provider, "_qualified_hard_clock_basis", side_effect=lambda key=name: probe(key)))
        stack.enter_context(patch("optpilot._batch_runner.require_batch_support", case._only_known_gate))
        runner = BatchEvaluationRunner(case.store, case.launch["evaluation"], case.launch["runtime"],
            state_dir=case.root / "controller", simulation_backend=case.backend, procedure_backend=case.procedure,
            function_backend=case.functions, initialization_schema=case.launch["initialization_schema"],
            run_id=case.launch["run_id"], guarded_adapter=deployment)
        submission = runner.procedure_submission
        deadline = read_wall_time(case.store, runner.run_id)["deadlines"]["hard"]
        while time.time() < deadline - 5:
            result = runner.step()
            if result["run"]["sealed_at"] is not None:
                raise AssertionError("Procedure ended before the injected fault.")
            with read_database(case.store) as db:
                methods = [r[0] for r in db.execute(
                    "SELECT method FROM evaluation_requests WHERE channel='service' ORDER BY rowid")]
            if methods == settings["methods"]:
                worker = None
                if "measure" in methods:
                    worker = _active_decision(case)
                    if not worker:
                        time.sleep(.05)
                        continue
                job = case.isolated.journal.read(submission)
                identity = job["container_id"]
                current = case.isolated._inspect(identity, job["request"])
                if "host_release_intent" in job and _verify_target(current, job):
                    marker = case.isolated._command(["container", "exec", "--user", "65532:65532",
                                                      identity, "/usr/bin/test", "-f", "/work/confirmed"])
                    if marker.returncode == 0:
                        inspection = None
                        if worker:
                            # The real Adapter has replied, but the controller
                            # disappears before Core reconciles the saved snapshot.
                            with read_database(case.store) as db:
                                call, = db.execute("""SELECT call_id,connection_id FROM evaluation_calls
                                                      JOIN evaluation_measurements USING(measurement_id)""")
                            request = runner.coordinator.adapter_request("inspect_call", dict(call), connection=call["connection_id"])
                            inspection = request["journal_id"]
                            reply = runner.coordinator.dispatch(inspection)
                            case.assertEqual(reply["terminal"]["value"]["status"], "running")
                        (case.root / "observed.json").write_text(json.dumps({"pid": os.getpid(),
                            "submission": submission, "execution": runner.procedure_execution_id,
                            "time_namespaces": {k: v["time_namespace"] for k, v in clocks.items()},
                            "adapter_execution": runner.host.execution_id if deployment is not None else None,
                            "container": identity, "deadline": deadline, "worker": worker, "inspection": inspection}))
                        os._exit(37)  # no close(), Python cleanup, or atexit handlers
            time.sleep(.05)
    raise AssertionError("Procedure did not confirm the expected effects in time.")
