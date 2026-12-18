"""Function bridge provenance and recovery; provider failures use explicit doubles."""

import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import threading
import time
import unittest
from unittest.mock import patch

import test_evaluation_ledger as ledger_fixture
import optpilot.function_runtime as runtime_module
from optpilot._evaluation_computations import admit_computation, read_computation
from optpilot._evaluation_executions import read_execution
from optpilot._experiment_store import database
from optpilot._native_docker_engine import DockerEngineStartNotDispatched
from optpilot._worker_process import ProcessOutput
from optpilot.definition_resources import freeze_directory, freeze_file
from optpilot.definition_store import register_definition
from optpilot.docker_execution_backend import DockerExecutionBackend
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.function_runtime import FunctionRuntimeUnavailable, resolve_function_runtime, run_computation


def raw_output(stdout="null", **changes):
    value = {"exit_code": 0, "stdout": stdout, "stderr": "", "stdout_bytes": len(stdout.encode()), "stderr_bytes": 0,
             "stdout_truncated": False, "stderr_truncated": False, "timed_out": False, "cancelled": False, "launch_error": None}
    value.update(changes)
    return value


class BackendDouble:
    """A durable-submission simulation, never claimed as an isolation backend."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.config = {"test_double": True}
        self.output = raw_output()
        self.state = "succeeded"
        self.uncertainty = False
        self.result_status = "available"
        self.effects, self.requests = set(), {}
        self.lock = threading.Lock()
        self.response_loss = False
        self.ready = True

    def binding(self, store):
        return {"adapter": {**self.fixture.function, "options_schema": {"type": "null"}},
                "config": deepcopy(self.config), "credentials": {}}

    def describe(self):
        return {"backend_id": "function-runtime-double", "config_schema": True, "input_schema": True,
                "request_schema": True, "result_schema": True, "tools": {}, "meters": {}}

    def open(self):
        return self.describe()

    def prepare(self, input, limits):
        if limits:
            raise AssertionError("No budget capabilities are claimed by this bridge.")
        value = {"ready": self.ready, "issues": [] if self.ready else ["test provider unavailable"],
                 "versions": [input["source"]["ref"]], "estimates": {}}
        if self.ready:
            value["request"] = {"input": deepcopy(input), "config": deepcopy(self.config)}
        return value

    def submit(self, submission_id, request):
        with database(self.fixture.store) as db:
            execution = db.execute("SELECT execution_id FROM evaluation_executions WHERE submission_id=?", (submission_id,)).fetchone()
            assert execution is not None, "intent must precede effects"
            attempts = db.execute("SELECT attempts_json FROM evaluation_computations WHERE computation_id=?",
                                  (submission_id.removeprefix("function:"),)).fetchone()[0]
            assert execution["execution_id"] in json.loads(attempts), "attempt link must precede effects"
        with self.lock:
            if submission_id in self.requests:
                assert self.requests[submission_id] == request
            self.requests[submission_id] = deepcopy(request)
            self.effects.add(submission_id)
            if self.response_loss:
                self.response_loss = False
                raise ConnectionError("response lost after native acceptance")
        return {"status": self.state, "uncertainty": self.uncertainty,
                "backend_execution_id": "native:" + submission_id, "native": {"provider": "test-double"}}

    def results(self, identity):
        if identity.removeprefix("native:") not in self.effects:
            raise AssertionError("unknown native execution")
        value = {"status": self.result_status, "issues": [], "usage": []}
        if self.result_status in ("available", "incomplete"):
            value["value"] = deepcopy(self.output)
        return value


@unittest.skipIf(runtime_module.fcntl is None, "Function runtime requires POSIX flock")
class FunctionRuntimeTest(unittest.TestCase):
    def setUp(self):
        ledger_fixture.EvaluationLedgerTest.setUp(self)
        source = self.root / "function"
        source.mkdir()
        (source / "function.py").write_text("import json,sys\nprint(json.dumps(json.load(sys.stdin)))\n")
        self.function = {"source": freeze_directory(self.store, source), "command": ["python3", "function.py"]}
        document = deepcopy(self.document)
        document["spec"]["permissions"] = self.function
        self.version = register_definition(self.store, document, artifact_id="runtime-evaluation")["ref"]
        allocate_evaluation(self.store, self.version, self.runtime, run_id="runtime-run", at=1)
        admit_evaluation(self.store, "runtime-run", resolution={}, at=2)
        self.backend = BackendDouble(self)
        self.counter = 0

    def resolution(self, input=None, **changes):
        return resolve_function_runtime(self.store, "runtime-run", owner_version=self.version,
            function_pointer="/spec/permissions", input=input, backend=self.backend, **changes)

    def admit(self, input=None, *, resolution=None, **changes):
        self.counter += 1
        return admit_computation(self.store, "runtime-run", purpose="permissions", owner_version=self.version,
            function_pointer="/spec/permissions", cause_key="function-" + str(self.counter), input=input,
            resolution=self.resolution(input, **changes) if resolution is None else resolution)

    def run_function(self, computation):
        return run_computation(self.store, computation["computation_id"], backend=self.backend)

    def file(self, name, data):
        path = self.root / name
        path.write_text(data)
        return freeze_file(self.store, path)

    def deadline_backend(self):
        return DockerExecutionBackend(self.root / "deadline-backend", resource_store=self.store, image_id="sha256:" + "a" * 64)

    def test_wall_time_resolves_two_preparations_and_requires_a_trusted_estimate(self):
        self.backend = self.deadline_backend()
        deadline = time.time() + 30
        limit = {"meter": "wall_time_seconds", "enforcement": "admission", "deadline": deadline}
        with patch.object(self.backend, "_connect"), patch.object(self.backend, "prepare", wraps=self.backend.prepare) as prepare:
            with self.assertRaisesRegex(FunctionRuntimeUnavailable, "trusted duration estimate"):
                self.resolution(applied_limits=[limit])
            self.assertEqual(prepare.call_args.args[1], [])
            with self.assertRaisesRegex(FunctionRuntimeUnavailable, "estimated function duration"):
                self.resolution(applied_limits=[limit], wall_time_estimate=60)
            resolution = self.resolution(applied_limits=[limit], wall_time_estimate=1)
            self.assertEqual([call.args[1] for call in prepare.call_args_list[-2:]], [[], [limit]])
        self.assertEqual(resolution["wall_time_admission"], {"applied_limits": [limit], "estimate_seconds": 1})
        self.assertEqual(resolution["prepared"]["request"]["deadline"], deadline)
        self.assertEqual(resolution["prepared"]["estimates"], {})

    def test_deadline_refusal_before_native_start_recovers_the_original_submission(self):
        self.backend = self.deadline_backend()
        deadline = time.time() + 30
        limit = {"meter": "wall_time_seconds", "enforcement": "admission", "deadline": deadline}
        with patch.object(self.backend, "_connect"):
            computation = self.admit(applied_limits=[limit], wall_time_estimate=1)
        submission = "function:" + computation["computation_id"]
        submit = self.backend.submit

        def lose_response(submission_id, request):
            state = submit(submission_id, request)
            self.assertEqual(state["status"], "rejected")
            self.assertNotIn("backend_execution_id", state)
            raise ConnectionError("deadline refusal persisted but controller lost response")

        with patch("optpilot.docker_execution_backend.time", return_value=deadline), patch.object(self.backend, "_connect") as connect, \
                patch.object(self.backend, "submit", side_effect=lose_response):
            with self.assertRaises(ConnectionError):
                self.run_function(computation)
            connect.assert_not_called()
        pending = read_computation(self.store, computation["computation_id"])
        self.assertIsNone(pending["finished_at"])
        self.assertEqual(len(pending["attempts"]), 1)

        self.backend = self.deadline_backend()
        with patch.object(self.backend, "_connect") as connect, patch.object(self.backend, "prepare") as prepare:
            result = self.run_function(computation)
            self.assertEqual(result["error"]["code"], "deadline_expired")
            self.assertEqual(result["attempts"], pending["attempts"])
            connect.assert_not_called()
            prepare.assert_not_called()
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["request"], computation["resolution"]["prepared"]["request"])
        self.assertEqual(execution["state"], self.backend.inspect(submission))
        self.assertEqual(execution["result"]["status"], "unavailable")
        self.assertIsNone(execution["backend_execution_id"])
        self.assertEqual(run_computation(self.store, computation["computation_id"], backend=None), result)

    def test_created_function_retries_the_original_start_after_pre_dispatch_failure(self):
        directory = self.root / "native-functions"
        image = "sha256:" + "a" * 64
        container = "b" * 64

        def reopen():
            return DockerExecutionBackend(directory, resource_store=self.store, image_id=image, native_engine_reads=True)

        def unlock_staged_input():
            for path in (directory / "jobs").rglob("*"):
                if path.is_dir():
                    path.chmod(0o755)

        self.backend = reopen()
        self.addCleanup(unlock_staged_input)
        created = {"Id": container, "Image": image, "Created": "2026-01-01T00:00:00Z",
                   "State": {"Status": "created"}}

        def create(name, configuration, *, before_dispatch):
            self.assertTrue(before_dispatch())
            self.assertEqual(self.backend.journal.read(submission)["phase"], "create_intent")
            self.assertEqual(name, self.backend._name(submission))
            self.assertEqual(configuration["Image"], image)
            return 201, container

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", return_value=created), \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, b"", b"", 0)) as command, \
                patch.object(self.backend, "_engine_reader") as engine:
            computation = self.admit()
            submission = "function:" + computation["computation_id"]
            engine.create_container.side_effect = create
            engine.start_container.side_effect = DockerEngineStartNotDispatched
            pending = self.run_function(computation)
            engine.create_container.assert_called_once()
            command.assert_not_called()

        self.assertIsNone(pending["finished_at"])
        self.assertEqual(len(pending["attempts"]), 1)
        execution = read_execution(self.store, pending["attempts"][0])
        self.assertEqual(execution["backend_execution_id"], container)
        self.assertTrue(execution["state"]["uncertainty"])
        saved = self.backend.journal.read(submission)
        self.assertEqual(saved["phase"], "created")

        self.backend = reopen()
        exited = {**created, "State": {"Status": "exited", "ExitCode": 0, "FinishedAt": "2026-01-01T00:00:01Z"}}
        envelope = {"value": raw_output(), "raw_stdout_base64": base64.b64encode(b"null").decode("ascii"),
                    "raw_stderr_base64": ""}

        def start(identity, *, before_dispatch):
            self.assertEqual(identity, container)
            self.assertTrue(before_dispatch())
            self.assertEqual(self.backend.journal.read(submission)["phase"], "start_intent")
            return 204

        with patch.object(self.backend, "_connect"), patch.object(self.backend, "_inspect", side_effect=[created, exited, exited]), \
                patch.object(self.backend, "_engine_reader") as engine, \
                patch.object(self.backend, "_command", return_value=ProcessOutput(0, json.dumps(envelope).encode(), b"", 0)) as command:
            engine.start_container.side_effect = start
            result = self.run_function(computation)
            engine.create_container.assert_not_called()
            engine.start_container.assert_called_once()
            command.assert_called_once_with(["container", "logs", container])

        self.assertEqual(result["attempts"], pending["attempts"])
        self.assertIsNotNone(result["finished_at"])
        self.assertIsNone(result["error"])
        self.assertIsNone(result["output"])
        finished = read_execution(self.store, result["attempts"][0])
        self.assertEqual(finished["backend_execution_id"], container)
        self.assertEqual(finished["request"], execution["request"])
        self.assertEqual(self.backend.journal.read(submission)["stage"], saved["stage"])

    def test_null_zero_false_and_empty_string_are_actual_outputs(self):
        for output in (None, 0, False, "", [], {}):
            with self.subTest(output=output):
                self.backend.output = raw_output(json.dumps(output))
                computation = self.admit(output)
                result = self.run_function(computation)
                self.assertIn("output", result)
                self.assertEqual(result["output"], output)
                self.assertIsNone(result["error"])
                self.assertEqual(len(result["attempts"]), 1)
                execution = read_execution(self.store, result["attempts"][0])
                self.assertEqual(execution["input"]["stdin"], output)
                self.assertEqual(execution["input"]["source"], self.function["source"])
                self.assertEqual(self.run_function(computation), result)
        self.assertEqual(len(self.backend.effects), 6)

    def test_grants_are_explicit_exact_input_resources_and_frozen(self):
        allowed, hidden = self.file("allowed.txt", "frozen"), self.file("hidden.txt", "secret")
        input = {"grant": allowed, "ungranted": hidden}
        computation = self.admit(input, grants=[allowed])
        (self.root / "allowed.txt").write_text("changed")
        result = self.run_function(computation)
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["input"]["resources"], [allowed])
        self.assertEqual(execution["input"]["stdin"], input)
        self.assertEqual(execution["backend_binding"]["credentials"], {})
        for grants in ([hidden], [allowed, allowed]):
            with self.subTest(grants=grants), self.assertRaises(ValueError):
                self.resolution({"grant": allowed}, grants=grants)

    def test_ungranted_resource_lookalikes_are_ordinary_business_json(self):
        input = [{"class": "File", "ref": "business-key"}, {"class": "Directory", "ref": "business-key"}]
        result = self.run_function(self.admit(input, grants=[]))
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["input"]["stdin"], input)
        self.assertEqual(execution["input"]["resources"], [])

    def test_unrelated_lookalike_collision_does_not_reject_an_explicit_valid_grant(self):
        allowed = self.file("allowed.txt", "explicit grant")
        input = {"allowed": allowed, "business": [
            {"class": "File", "ref": "business-key"}, {"class": "Directory", "ref": "business-key"},
        ]}
        result = self.run_function(self.admit(input, grants=[allowed]))
        execution = read_execution(self.store, result["attempts"][0])
        self.assertEqual(execution["input"]["stdin"], input)
        self.assertEqual(execution["input"]["resources"], [allowed])
        with self.assertRaises(ValueError):
            self.resolution(input, grants=[{"class": "File", "ref": "business-key"}])

    def test_limits_and_unsupported_preparation_fail_before_effects(self):
        for changes in ({"max_input_bytes": 0}, {"max_output_bytes": True}, {"max_input_bytes": 2**30}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.resolution(**changes)
        with self.assertRaises(ValueError):
            self.resolution("too large", max_input_bytes=3)
        self.backend.ready = False
        with self.assertRaises(FunctionRuntimeUnavailable):
            self.resolution()
        self.assertFalse(self.backend.effects)

    def test_new_resolution_rechecks_the_same_input_after_transient_unavailability(self):
        prepare = self.backend.prepare
        seen = []

        def temporary_outage(input, limits):
            seen.append(deepcopy(input))
            self.backend.ready = len(seen) > 1
            return prepare(input, limits)

        self.backend.prepare = temporary_outage
        resolution = self.resolution({"signal": "ready"})
        self.assertTrue(resolution["prepared"]["ready"])
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertFalse(self.backend.effects)

    def test_admitted_computation_waits_for_the_original_provider_to_recover(self):
        computation = self.admit({"signal": "ready"})
        self.backend.ready = False
        self.assertEqual(self.run_function(computation), computation)
        self.assertFalse(self.backend.effects)
        self.backend.ready = True
        recovered = self.run_function(computation)
        self.assertIsNotNone(recovered["finished_at"])
        self.assertEqual(recovered["computation_id"], computation["computation_id"])
        self.assertEqual(len(recovered["attempts"]), 1)
        self.assertEqual(self.backend.effects, {"function:" + computation["computation_id"]})

    def test_resolution_cannot_be_reused_for_different_input_or_native_request(self):
        resolution = self.resolution({"original": 1})
        computation = self.admit({"changed": 2}, resolution=resolution)
        with self.assertRaisesRegex(ValueError, "different function input"):
            self.run_function(computation)
        resolution = self.resolution(None)
        resolution["prepared"]["request"]["input"]["command"] = ["wrong-command"]
        computation = self.admit(resolution=resolution)
        with self.assertRaisesRegex(ValueError, "Native preparation differs"):
            self.run_function(computation)
        self.assertFalse(self.backend.effects)

    def test_changed_backend_binding_cannot_run_fixed_computation(self):
        computation = self.admit()
        self.backend.config["changed"] = True
        with self.assertRaisesRegex(ValueError, "Backend binding differs"):
            self.run_function(computation)
        self.assertFalse(self.backend.effects)

    def test_response_loss_recovers_original_submission_and_attempt(self):
        computation = self.admit()
        self.backend.response_loss = True
        with self.assertRaises(ConnectionError):
            self.run_function(computation)
        pending = read_computation(self.store, computation["computation_id"])
        self.assertIsNone(pending["finished_at"])
        self.assertEqual(len(pending["attempts"]), 1)
        result = self.run_function(computation)
        self.assertEqual(result["attempts"], pending["attempts"])
        self.assertEqual(len(self.backend.effects), 1)

    def test_pending_and_uncertain_execution_never_finish_or_allocate_another_attempt(self):
        computation = self.admit()
        self.backend.state, self.backend.result_status = "running", "pending"
        pending = self.run_function(computation)
        self.assertIsNone(pending["finished_at"])
        self.backend.state, self.backend.uncertainty = "submitted", True
        uncertain = self.run_function(computation)
        execution = read_execution(self.store, uncertain["attempts"][0])
        self.assertEqual(execution["state"]["status"], "running")
        self.assertTrue(execution["state"]["uncertainty"])
        self.assertIsNone(uncertain["finished_at"])
        self.backend.state, self.backend.result_status, self.backend.uncertainty = "succeeded", "available", False
        result = self.run_function(computation)
        self.assertEqual(result["attempts"], pending["attempts"])
        self.assertEqual(len(self.backend.effects), 1)

    def test_result_saved_before_bridge_crash_is_finished_without_resubmission(self):
        computation = self.admit()
        with patch("optpilot.function_runtime.finish_computation", side_effect=RuntimeError("bridge interrupted")):
            with self.assertRaises(RuntimeError):
                self.run_function(computation)
        self.backend.ready = False
        # No live provider, binding regeneration or preparation is required to
        # finish the already saved exact terminal execution observation.
        result = run_computation(self.store, computation["computation_id"], backend=None)
        self.assertIn("output", result)
        with patch.object(self.backend, "binding", side_effect=AssertionError("finished read needs no backend")):
            self.assertEqual(self.run_function(computation), result)

    def test_parallel_retry_has_one_native_effect_and_one_core_attempt(self):
        computation = self.admit()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.run_function(computation), range(4)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(len(results[0]["attempts"]), 1)
        self.assertEqual(len(self.backend.effects), 1)

    def test_nonzero_empty_malformed_multiple_and_nonfinite_outputs_are_durable_failures(self):
        cases = [
            (raw_output("0", exit_code=7, stderr="diagnostic", stderr_bytes=10), "nonzero_exit"),
            (raw_output(""), "invalid_json_output"), (raw_output("{} {}"), "invalid_json_output"),
            (raw_output("not-json"), "invalid_json_output"), (raw_output("NaN"), "invalid_json_output"),
            (raw_output('{"x":1,"x":2}'), "invalid_json_output"),
            (raw_output("0", stdout_truncated=True, stdout_bytes=9999), "output_limit"),
            (raw_output("0", stderr_truncated=True, stderr_bytes=9999), "output_limit"),
            (raw_output("0", timed_out=True), "timed_out"),
        ]
        for raw, code in cases:
            with self.subTest(code=code, raw=raw):
                self.backend.output = raw
                computation = self.admit()
                result = self.run_function(computation)
                self.assertNotIn("output", result)
                self.assertEqual(result["error"]["code"], code)
                execution = read_execution(self.store, result["attempts"][0])
                self.assertEqual(execution["result"]["value"], raw)
                self.assertEqual(self.run_function(computation), result)

    def test_native_output_larger_than_bridge_limit_has_bounded_diagnostics(self):
        self.backend.output = raw_output("x" * 100)
        result = self.run_function(self.admit(max_output_bytes=16))
        self.assertEqual(result["error"]["code"], "backend_protocol_error")
        self.assertEqual(len(result["error"]["diagnostics"]["stdout"]), 16)

    def test_utf8_diagnostic_cut_does_not_expand_past_byte_limit(self):
        self.backend.output = raw_output("你好")
        result = self.run_function(self.admit(max_output_bytes=4))
        self.assertLessEqual(len(result["error"]["diagnostics"]["stdout"].encode("utf-8")), 4)

    def test_incomplete_invalid_utf8_evidence_is_failure_not_replacement_json(self):
        self.backend.result_status = "incomplete"
        self.backend.output = raw_output("", launch_error="invalid_utf8", stdout_bytes=1)
        result = self.run_function(self.admit())
        self.assertNotIn("output", result)
        self.assertEqual(result["error"]["code"], "backend_result_incomplete")
        self.assertEqual(result["error"]["diagnostics"]["launch_error"], "invalid_utf8")

    def test_incomplete_output_retrieval_remains_pending_and_recovers_original_execution(self):
        computation = self.admit()
        for partial in (None, raw_output("0")):
            with patch.object(self.backend, "results", return_value={
                "status": "incomplete", "issues": ["output retrieval interrupted"], "usage": [],
                **({"value": partial} if partial is not None else {}),
            }):
                pending = self.run_function(computation)
            self.assertIsNone(pending["finished_at"])
            self.assertEqual(len(pending["attempts"]), 1)
        self.backend.output = raw_output("0")
        # Runtime readiness is irrelevant to an existing native submission.
        self.backend.ready = False
        recovered = self.run_function(computation)
        self.assertEqual(recovered["output"], 0)
        self.assertEqual(recovered["attempts"], pending["attempts"])
        self.assertEqual(len(self.backend.effects), 1)

    def test_finished_result_does_not_need_original_provider_or_implementation(self):
        computation = self.admit()
        result = self.run_function(computation)
        self.assertEqual(run_computation(self.store, computation["computation_id"], backend=None), result)


if __name__ == "__main__":
    unittest.main()
