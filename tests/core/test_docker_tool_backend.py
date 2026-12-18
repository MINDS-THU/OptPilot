"""Fixed tool preparation and original-identity recovery, without native execution."""

from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from jsonschema import ValidationError

from optpilot._docker_execution_contract import EXECUTION_COUNT_METER
from optpilot._docker_execution_journal import SubmissionConflict
from optpilot._evaluation_executions import _description, _prepared, _value
from optpilot.definition_resources import freeze_directory
from optpilot.docker_tool_backend import DockerToolBackend


IMAGE = "sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337"


@unittest.skipUnless(os.name == "posix", "Local Docker tool authority requires POSIX")
class DockerToolBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = self.root / "store"
        source = self.root / "source"
        source.mkdir()
        (source / "main.py").write_text("raise AssertionError('unit tests never run tool source')\n")
        self.tools = {"echo": {"program": {"source": freeze_directory(self.store, source), "command": ["python3", "main.py"]},
                               "arguments_schema": {"type": "integer"}, "result_schema": {"type": "integer"}}}
        self.backend = self.open()

    def open(self, **changes):
        return DockerToolBackend(self.root / "provider", resource_store=self.store, image_id=IMAGE,
                                 tools=changes.pop("tools", self.tools), **changes)

    def prepared(self, arguments=7, limits=None):
        with patch.object(self.backend.execution, "_connect"):
            prepared = self.backend.prepare_tool("echo", arguments, limits)
        self.assertTrue(prepared["ready"], prepared)
        _prepared(prepared)
        _value(prepared["request"], self.backend.describe()["request_schema"], "request")
        return prepared["request"]

    def native(self, request, *, stdout="7\n", status="succeeded", phase="start_intent"):
        execution = self.backend.execution
        value = {"exit_code": 0, "stdout": stdout, "stderr": "", "stdout_bytes": len(stdout.encode()),
                 "stderr_bytes": 0, "stdout_truncated": False, "stderr_truncated": False,
                 "timed_out": False, "cancelled": False, "launch_error": None}
        raw = {"status": "available", "value": value, "usage": [{"cost_id": "native:wall", "meter": "wall_time_seconds",
                "amount": 1, "record_ids": []}], "issues": []}
        state = {"status": status, "uncertainty": False, "backend_execution_id": "original-native", "native": {}}
        execution.journal.admit("call", request["execution"], {"container_id": "original-native", "result": raw,
            "status": state, "phase": phase, "native": {"State": {"StartedAt": "2026-01-01T00:00:00Z"}}})
        with patch.object(execution, "submit", return_value=state):
            self.backend.submit("call", request)
        return raw, state

    def test_effect_free_prepare_and_fixed_description_are_core_compatible(self):
        with patch.object(self.backend.execution, "_connect"), patch.object(self.backend.execution, "submit") as submit:
            first = self.backend.prepare_tool("echo", 7, [])
            second = self.backend.prepare_tool("echo", 7, [])
        submit.assert_not_called()
        self.assertEqual(first, second)
        self.assertEqual(first["request"]["execution"]["input"], {
            **self.tools["echo"]["program"], "stdin": {"arguments": 7}, "resources": []})
        for journal in (self.backend.journal, self.backend.execution.journal):
            with journal.database() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
        description = self.backend.describe()
        _description(description)
        _value({"tool": "echo", "arguments": 7}, description["input_schema"], "input")
        self.assertEqual(description["tools"]["echo"]["result_schema"], {"type": "integer"})
        self.assertFalse(self.backend.isolation_profile()["additional_resource_grants"])
        self.assertFalse(self.backend.prepare({}, [])["ready"])

    def test_invalid_names_arguments_and_external_schema_never_contact_native_engine(self):
        with patch.object(self.backend.execution, "_connect") as connect:
            for name, value in (("unknown", 7), ("echo", True), ("echo", "7"), ("echo", float("inf"))):
                self.assertFalse(self.backend.prepare_tool(name, value, [])["ready"])
            connect.assert_not_called()
        tools = deepcopy(self.tools)
        tools["echo"]["arguments_schema"] = {"$ref": "https://invalid.example.test/never-fetch.json"}
        backend = DockerToolBackend(self.root / "external", resource_store=self.store, image_id=IMAGE, tools=tools)
        with patch("urllib.request.urlopen", side_effect=AssertionError("No schema network")), patch.object(backend.execution, "_connect") as connect:
            self.assertFalse(backend.prepare_tool("echo", {}, [])["ready"])
            connect.assert_not_called()

    def test_fixed_deployment_cannot_change_catalog_source_schema_or_credentials(self):
        for change in (lambda tool: tool["program"]["command"].append("changed"),
                       lambda tool: tool.update(result_schema=True)):
            tools = deepcopy(self.tools)
            change(tools["echo"])
            with self.assertRaises(SubmissionConflict):
                self.open(tools=tools)
        with self.assertRaisesRegex(ValueError, "credentials"):
            self.backend.open(credentials={"token": "secret"})
        self.assertEqual(self.open().backend_id, self.backend.backend_id)
        self.tools["echo"]["program"]["command"].append("caller-mutated")
        self.assertNotEqual(self.tools, self.backend.tools)

    def test_submit_rejects_argument_command_and_grant_changes_before_native_dispatch(self):
        request = self.prepared()
        for field in ("arguments", "command", "resources", "tool_version"):
            value = deepcopy(request)
            if field == "arguments":
                value[field] = 8
            elif field == "command":
                value["execution"]["input"][field] = ["python3", "-c", "print('escape')"]
            elif field == "resources":
                value["execution"]["input"][field] = [self.tools["echo"]["program"]["source"]]
            else:
                value[field] = "changed"
            with self.subTest(field=field), patch.object(self.backend.execution, "submit") as submit:
                with self.assertRaises((ValueError, ValidationError)):
                    self.backend.submit("call", value)
                submit.assert_not_called()

    def test_same_native_request_under_another_tool_is_still_identity_conflict(self):
        tools = deepcopy(self.tools)
        tools["other"] = deepcopy(tools["echo"])
        backend = DockerToolBackend(self.root / "two", resource_store=self.store, image_id=IMAGE, tools=tools)
        with patch.object(backend.execution, "_connect"):
            first = backend.prepare_tool("echo", 7)["request"]
            second = backend.prepare_tool("other", 7)["request"]
        self.assertEqual(first["execution"], second["execution"])
        with patch.object(backend.execution, "submit", side_effect=OSError("lost receipt")):
            with self.assertRaises(OSError):
                backend.submit("same", first)
        self.assertTrue(backend.inspect("same")["uncertainty"])
        with self.assertRaises(SubmissionConflict):
            backend.submit("same", second)

    def test_business_result_and_durable_costs_survive_reopen(self):
        request = self.prepared()
        raw, _ = self.native(request, stdout="7\n")
        result = self.backend.results("original-native")
        self.assertEqual(result, {"status": "available", "value": 7, "usage": raw["usage"], "issues": []})
        reopened = self.open()
        self.assertEqual(reopened.submission_result("call"), result)
        self.assertEqual(reopened.final_usage("call"), raw["usage"])
        self.assertIsNone(reopened.budget_usage("call"))
        with self.assertRaises(SubmissionConflict):
            reopened.inspect("call", "wrong-native")

    def test_malformed_failed_and_truncated_output_never_becomes_business_value(self):
        for label, update in (("schema", {"stdout": '"wrong-type"'}), ("duplicate", {"stdout": '{"x":1,"x":2}'}),
                              ("multiple", {"stdout": "7\n8"}), ("nonfinite", {"stdout": "NaN"}),
                              ("failure", {"exit_code": 1}), ("truncated", {"stdout_truncated": True}),
                              ("cancelled", {"cancelled": True})):
            with self.subTest(case=label):
                self.backend = DockerToolBackend(self.root / label, resource_store=self.store, image_id=IMAGE, tools=self.tools)
                request = self.prepared()
                raw, _ = self.native(request)
                raw["value"].update(update)
                job = self.backend.execution.journal.read("call")
                job["result"] = raw
                self.backend.execution.journal.save("call", job)
                result = self.backend.results("original-native")
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["usage"], raw["usage"])
                self.assertEqual(self.backend.final_usage("call"), raw["usage"])

    def test_pre_native_cancellation_is_durable_and_zero_count_only_when_enabled(self):
        backend = DockerToolBackend(self.root / "count", resource_store=self.store, image_id=IMAGE, tools=self.tools,
                                    meter_execution_count=True)
        with patch.object(backend.execution, "_connect"):
            prepared = backend.prepare_tool("echo", 7, [{"meter": EXECUTION_COUNT_METER, "limit": 1, "enforcement": "hard"}])
        self.assertEqual(prepared["estimates"], {EXECUTION_COUNT_METER: 1})
        self.assertIsNone(backend.budget_usage("call"))
        request = prepared["request"]
        state = backend.cancel_submission("call", request)
        self.assertEqual(state["status"], "cancelled")
        with patch.object(backend.execution, "submit") as submit:
            self.assertEqual(backend.submit("call", request), state)
            submit.assert_not_called()
        self.assertEqual(backend.submission_result("call")["status"], "unavailable")
        self.assertEqual(backend.budget_usage("call"), [])
        self.assertEqual(backend.final_usage("call"), [])

    def test_hard_wall_time_is_unavailable_and_admission_cutoff_is_preserved(self):
        with patch.object(self.backend.execution, "_connect") as connect:
            self.assertFalse(self.backend.prepare_tool("echo", 7, [{"meter": "wall_time_seconds", "deadline": 2e9,
                                                                   "enforcement": "hard"}])["ready"])
            connect.assert_not_called()
        self.assertEqual(self.backend.describe()["meters"]["wall_time_seconds"]["enforcement"], [])
        request = self.prepared(limits=[{"meter": "wall_time_seconds", "deadline": 2e9, "enforcement": "admission"}])
        self.assertEqual(request["execution"]["deadline"], 2e9)
        with patch("optpilot.docker_execution_backend.time", return_value=2e9), patch.object(self.backend.execution, "_connect") as connect:
            self.assertEqual(self.backend.submit("call", request)["status"], "rejected")
            connect.assert_not_called()
        self.assertEqual(self.backend.final_usage("call"), [])

    def test_pending_native_acquisition_keeps_final_usage_unknown(self):
        request = self.prepared()
        _, _ = self.native(request)
        job = self.backend.execution.journal.read("call")
        job["result"] = None
        self.backend.execution.journal.save("call", job)
        pending = {"status": "pending", "usage": [], "issues": ["not acquired"]}
        with patch.object(self.backend.execution, "submission_result", return_value=pending):
            self.assertEqual(self.backend.submission_result("call"), pending)
            self.assertIsNone(self.backend.final_usage("call"))

    def test_metered_final_usage_waits_for_original_count_even_after_result_is_available(self):
        self.backend = DockerToolBackend(self.root / "count", resource_store=self.store, image_id=IMAGE,
                                         tools=self.tools, meter_execution_count=True)
        raw, _ = self.native(self.prepared())
        journal = self.backend.execution.journal
        job = journal.read("call")
        started = job["native"]["State"].pop("StartedAt")
        journal.save("call", job)
        self.assertEqual(self.backend.submission_result("call")["value"], 7)
        self.assertIsNone(self.backend.final_usage("call", "original-native"))

        job["native"]["State"]["StartedAt"] = started
        journal.save("call", job)
        count = self.backend.budget_usage("call", "original-native")
        self.assertEqual([(item["meter"], item["amount"]) for item in count], [(EXECUTION_COUNT_METER, 1)])
        self.assertEqual(self.backend.final_usage("call", "original-native"), [*raw["usage"], *count])
        self.assertEqual(self.backend.submission_result("call")["value"], 7)

    def test_cancel_tombstones_admitted_or_staged_work_without_native_effects(self):
        request = self.prepared()
        for phase in ("admitted", "staged"):
            with self.subTest(phase=phase):
                state = {"status": "submitted", "uncertainty": True, "native": {}}
                self.backend.execution.journal.admit(phase, request["execution"], {
                    "container_id": None, "phase": phase, "native": None, "status": state,
                    "result": None, "cancel_requested": False})
                with patch.object(self.backend.execution, "_connect", side_effect=AssertionError("native effect")), \
                     patch.object(self.backend.execution, "submit", side_effect=AssertionError("new dispatch")):
                    cancelled = self.backend.cancel_submission(phase, request)
                    self.assertEqual(cancelled["status"], "cancelled")
                    self.assertFalse(cancelled["uncertainty"])
                    recovered = self.open()
                    self.assertEqual(recovered.submit(phase, request), cancelled)
                    self.assertEqual(recovered.inspect(phase), cancelled)
                    self.assertEqual(recovered.final_usage(phase), [])
                    self.assertEqual(recovered.submission_result(phase)["status"], "unavailable")

    def test_cancel_does_not_tombstone_unknown_create_intent(self):
        request = self.prepared()
        unknown = {"status": "submitted", "uncertainty": True, "native": {"reason": "creation unknown"}}
        self.backend.execution.journal.admit("intent", request["execution"], {
            "container_id": None, "phase": "create_intent", "native": None, "status": unknown,
            "result": None, "cancel_requested": False})
        with patch.object(self.backend.execution, "inspect", return_value=unknown):
            self.assertEqual(self.backend.cancel_submission("intent", request), unknown)
        self.assertFalse(self.backend.journal.read("intent")["cancelled_before_submit"])
        self.assertIsNone(self.backend.final_usage("intent"))


if __name__ == "__main__":
    unittest.main()
