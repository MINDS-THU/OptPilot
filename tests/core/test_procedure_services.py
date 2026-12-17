"""Gateway authorization/recovery with an explicit permission-backend double."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import json
import os
import sqlite3
import sys
import time
from types import SimpleNamespace
import unittest

import test_evaluation_ledger as fixture
from test_function_runtime import BackendDouble, raw_output
from optpilot._batch_services import BatchProcedureServices
from optpilot._evaluation_requests import lookup_request, save_request_progress
from optpilot._experiment_store import database
from optpilot._procedure_contract import service_error
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.procedure_services import ProcedureService, ProcedureServiceGateway, procedure_service_resolution
from optpilot.procedure_runtime import LocalProcedureBackend
from optpilot.sdk.protocol import error_result


PARAMS = {"type": "object", "additionalProperties": False, "required": ["ref"],
          "properties": {"ref": {"type": "string"}}}


@unittest.skipUnless(os.name == "posix", "Procedure gateway currently requires POSIX flock")
class ProcedureGatewayTest(unittest.TestCase):
    def setUp(self):
        fixture.EvaluationLedgerTest.setUp(self)
        self.native = self.root / "actual-handler-effects.sqlite3"
        with sqlite3.connect(self.native) as db:
            db.execute("CREATE TABLE effects(journal TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        self.backend = BackendDouble(self)
        self.backend.output = raw_output("true")
        self.handler_calls = 0
        self.lose_response = False
        self.handler_pending = False
        self.invalid_result = False
        self.services = {"read_definition": ProcedureService(PARAMS, {"type": "integer"}, self.handler,
                                                             binding={"native": str(self.native)})}
        resolution = procedure_service_resolution(self.store, self.services, evaluation_version=self.version,
                                                  permission_backend=self.backend)
        allocate_evaluation(self.store, self.version, self.runtime, run_id="gateway-run")
        admitted = admit_evaluation(self.store, "gateway-run", resolution={"procedure_services": resolution})
        self.actor = admitted["procedure_run_id"]
        self.gateway = ProcedureServiceGateway(self.store, "gateway-run", self.services, self.backend)

    def handler(self, store, journal_id, params):
        saved = lookup_request(store, journal_id)
        self.assertEqual(saved["scope_id"], self.actor)
        self.assertTrue(saved["progress"]["procedure_service"]["handler_dispatched"])
        self.assertIsNotNone(saved["progress"]["procedure_service"]["permissions_computation_id"])
        self.handler_calls += 1
        with sqlite3.connect(self.native) as db:
            db.execute("INSERT OR IGNORE INTO effects VALUES (?,0)", (journal_id,))
        if self.lose_response:
            self.lose_response = False
            raise ConnectionError("effect committed; response lost")
        if self.handler_pending:
            return error_result("unconfirmed", "pending", "original effect still processing")
        return {"outcome": "ok", "value": "invalid" if self.invalid_result else 0}

    def request(self, identity="q", **changes):
        return {"id": identity, "method": "read_definition", "params": {"ref": "original"}, **changes}

    def records(self):
        with database(self.store) as db:
            return [dict(row) for row in db.execute("SELECT * FROM evaluation_requests WHERE channel='service'")]

    def computations(self):
        with database(self.store) as db:
            return [dict(row) for row in db.execute("SELECT * FROM evaluation_computations")]

    def effect_count(self):
        with sqlite3.connect(self.native) as db:
            return db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]

    def end(self, *, actor=False):
        with database(self.store) as db:
            if actor:
                db.execute("UPDATE evaluation_actors SET activity_ended_at=9999999999 WHERE run_id=?", (self.actor,))
            else:
                db.execute("UPDATE evaluation_runs SET activity_ended_at=9999999999 WHERE id='gateway-run'")
            db.commit()

    def test_real_core_intent_permission_input_then_handler_and_offline_terminal_replay(self):
        reply = self.gateway.dispatch(self.actor, self.request())
        self.assertEqual(reply, {"id": "q", "outcome": "ok", "value": 0})
        journal = self.records()[0]
        computation = self.computations()[0]
        self.assertEqual(computation["cause_key"], "service:" + journal["journal_id"] + ":permissions")
        with database(self.store) as db:
            access = json.loads(db.execute("SELECT bytes FROM blobs WHERE id=?", (computation["input_blob"],)).fetchone()[0])
        self.assertEqual(access, {"principal": {"role": "procedure", "run_id": self.actor},
                                  "service": "read_definition", "arguments": {"ref": "original"}})
        self.assertEqual(self.handler_calls, 1)
        offline = ProcedureServiceGateway(self.store, "gateway-run", {}, None)
        self.assertEqual(offline.dispatch(self.actor, self.request()), reply)
        self.assertEqual(self.handler_calls, 1)
        self.assertEqual(len(self.computations()), 1)

    def test_false_nonboolean_and_failed_permissions_never_invoke_handler(self):
        for index, output in enumerate(("false", "0", "null", "not JSON")):
            self.backend.output = raw_output(output)
            reply = self.gateway.dispatch(self.actor, self.request(str(index)))
            self.assertEqual(reply["outcome"], "rejected", reply)
            self.assertEqual(reply["error"]["code"], "permission_denied")
        self.assertEqual(self.handler_calls, 0)
        self.assertEqual(self.effect_count(), 0)

    def test_pending_permission_uses_same_computation_and_native_execution_after_retry(self):
        self.backend.state = "running"
        self.backend.result_status = "pending"
        first = self.gateway.dispatch(self.actor, self.request())
        self.assertEqual(first["outcome"], "unconfirmed")
        self.assertEqual(self.handler_calls, 0)
        original = self.computations()[0]["computation_id"]
        self.backend.state = "succeeded"
        self.backend.result_status = "available"
        reply = self.gateway.dispatch(self.actor, self.request())
        self.assertEqual(reply["outcome"], "ok", reply)
        self.assertEqual([row["computation_id"] for row in self.computations()], [original])
        self.assertEqual(len(self.backend.effects), 1)

    def test_lost_handler_response_reconciles_original_effect_after_activity_end_without_backend(self):
        self.lose_response = True
        first = self.gateway.dispatch(self.actor, self.request())
        self.assertEqual(first["outcome"], "unconfirmed")
        self.assertEqual(self.effect_count(), 1)
        self.end()
        gateway = ProcedureServiceGateway(self.store, "gateway-run", self.services, None)
        reply = gateway.dispatch(self.actor, self.request())
        self.assertEqual(reply["outcome"], "ok", reply)
        self.assertEqual(self.effect_count(), 1)
        fresh = gateway.dispatch(self.actor, self.request("new"))
        self.assertEqual(fresh["error"]["code"], "activity_ended")
        self.assertEqual(len(self.records()), 1)

    def test_permission_completed_after_actor_end_cannot_start_new_handler(self):
        self.backend.state, self.backend.result_status = "running", "pending"
        self.assertEqual(self.gateway.dispatch(self.actor, self.request())["outcome"], "unconfirmed")
        self.end(actor=True)
        self.backend.state, self.backend.result_status = "succeeded", "available"
        reply = self.gateway.dispatch(self.actor, self.request())
        self.assertEqual(reply["error"]["code"], "activity_ended")
        self.assertEqual(self.handler_calls, 0)

    def test_wrong_actor_reserved_fields_changed_contract_and_identity_conflict(self):
        allocate_evaluation(self.store, self.version, self.runtime, run_id="other")
        other = admit_evaluation(self.store, "other", resolution={})["procedure_run_id"]
        with self.assertRaises(ValueError):
            self.gateway.dispatch(other, self.request())
        bad = self.gateway.dispatch(self.actor, self.request("reserved", params={"ref": "x", "principal": {}}))
        self.assertEqual(bad["error"]["code"], "invalid_params")
        changed = {"read_definition": ProcedureService(PARAMS, {"type": "integer"}, self.handler, revision="changed")}
        with self.assertRaises(ValueError):
            ProcedureServiceGateway(self.store, "gateway-run", changed, self.backend).dispatch(self.actor, self.request())
        self.assertEqual(self.handler_calls, 0)
        self.assertEqual(self.gateway.dispatch(self.actor, self.request())["outcome"], "ok")
        conflict = self.gateway.dispatch(self.actor, self.request(params={"ref": "changed"}))
        self.assertEqual(conflict["error"]["code"], "identity_conflict")
        self.assertEqual(self.effect_count(), 1)

    def test_concurrent_same_id_is_one_handler_turn_and_receipt_is_protected(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: self.gateway.dispatch(self.actor, self.request()), range(2)))
        self.assertEqual(replies[0], replies[1])
        self.assertEqual(self.handler_calls, 1)
        journal = self.records()[0]["journal_id"]
        record = lookup_request(self.store, journal)
        receipt = record["progress"]["procedure_service"]
        saved = save_request_progress(self.store, journal, {})
        self.assertEqual(saved["progress"]["procedure_service"], receipt)
        with self.assertRaises(ValueError):
            save_request_progress(self.store, journal, {"procedure_service": {}})

    def test_handler_invalid_result_remains_unconfirmed_after_effect(self):
        self.invalid_result = True
        result = self.gateway.dispatch(self.actor, self.request())
        self.assertEqual(result["outcome"], "unconfirmed")
        self.assertEqual(self.effect_count(), 1)
        self.invalid_result = False
        self.assertEqual(self.gateway.dispatch(self.actor, self.request())["outcome"], "ok")
        self.assertEqual(self.effect_count(), 1)

    def test_measurement_summary_params_are_closed_at_host_and_gateway(self):
        run = "summary-run"
        batch = BatchProcedureServices(SimpleNamespace(store=self.store, run_id=run, environment_version="test"))
        service = replace(batch.definitions()["get_measurement"], handler=self.handler)
        services = {"get_measurement": service}
        resolution = procedure_service_resolution(self.store, services, evaluation_version=self.version,
                                                  permission_backend=self.backend)
        allocate_evaluation(self.store, self.version, self.runtime, run_id=run)
        self.actor = admit_evaluation(self.store, run, resolution={"procedure_services": resolution})["procedure_run_id"]
        gateway = ProcedureServiceGateway(self.store, run, services, self.backend)
        host = LocalProcedureBackend(self.root / "summary-host", resource_store=self.store)
        evaluation = self.document["spec"]
        native = {"program": evaluation["procedure"], "start": {"type": "program_started",
                  "program_run_id": self.actor, "role": "procedure", "options": evaluation["procedure_options"],
                  "evaluation": evaluation}, "services": {"get_measurement": {"params_schema": service.params_schema,
                  "result_schema": service.result_schema}}}
        prepared = host.prepare(native, [])
        self.assertTrue(prepared["ready"], prepared)
        host.store.admit(run, prepared["request"])

        def emit(identity, params):
            request = {"id": identity, "method": "get_measurement", "params": params}
            host.store.ingest(run, request, wire_bytes=len(json.dumps(request).encode()) + 1,
                              maximum=host.config["max_line_bytes"])
            return request

        params = {"measurement_id": "known"}
        for identity, invalid in (("unknown-view", {**params, "view": "full"}),
                                  ("unknown-key", {**params, "view": "summary", "extra": False}),
                                  ("missing-id", {"view": "summary"})):
            with self.subTest(identity=identity):
                request = emit(identity, invalid)
                self.assertEqual(host.request_state(run, identity)["reply"]["error"]["code"], "invalid_params")
                self.assertEqual(gateway.dispatch(self.actor, request)["error"]["code"], "invalid_params")
        self.assertEqual(self.handler_calls, 0)

        emit("legacy", params)
        summary = emit("summary", {**params, "view": "summary"})
        self.assertEqual(gateway.pump(host, run), [{"id": item, "outcome": "ok", "value": 0}
                                                   for item in ("legacy", "summary")])
        self.assertEqual(self.handler_calls, 2)
        # An independently offered older contract still controls what its handler accepts.
        old_params = {**service.params_schema, "properties": {"measurement_id": {"type": "string"}}}
        self.assertEqual(service_error(summary, {"get_measurement": {"params_schema": old_params}})
                         ["error"]["code"], "invalid_params")

    def test_actual_host_pump_does_not_repeat_consumed_terminal_request(self):
        source = self.root / "procedure-source"
        source.mkdir()
        (source / "procedure.py").write_text('''import json,sys
start=json.loads(sys.stdin.readline())
print(json.dumps({'id':'actual','method':'read_definition','params':{'ref':'original'}}),flush=True)
reply=json.loads(sys.stdin.readline())
assert reply=={'id':'actual','outcome':'ok','value':0}
''')
        document = deepcopy(self.document)
        document["spec"]["procedure"] = {"source": freeze_directory(self.store, source),
                                          "command": [sys.executable, "procedure.py"], "options_schema": {"type": "null"}}
        version = register_definition(self.store, document, artifact_id="actual-procedure")["ref"]
        resolution = procedure_service_resolution(self.store, self.services, evaluation_version=version,
                                                  permission_backend=self.backend)
        allocate_evaluation(self.store, version, self.runtime, run_id="actual-host")
        self.actor = admit_evaluation(self.store, "actual-host", resolution={"procedure_services": resolution})["procedure_run_id"]
        gateway = ProcedureServiceGateway(self.store, "actual-host", self.services, self.backend)
        host = LocalProcedureBackend(self.root / "procedure-host", resource_store=self.store)
        native = {"program": document["spec"]["procedure"], "start": {"type": "program_started",
                  "program_run_id": self.actor, "role": "procedure", "options": None, "evaluation": document["spec"]},
                  "services": {"read_definition": {"params_schema": PARAMS, "result_schema": {"type": "integer"}}}}
        prepared = host.prepare(native, [])
        self.assertTrue(prepared["ready"], prepared)
        state = host.submit("actual", prepared["request"])
        self.addCleanup(lambda: host.cancel(state["backend_execution_id"]))
        replies = []
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            replies.extend(gateway.pump(host, "actual"))
            status = host.inspect("actual")
            if status["status"] in ("succeeded", "failed") and not status["uncertainty"]:
                break
            time.sleep(0.02)
        self.assertEqual(status["status"], "succeeded", status)
        self.assertEqual(replies, [{"id": "actual", "outcome": "ok", "value": 0}])
        self.assertEqual(gateway.pump(host, "actual"), [])
        self.assertEqual(self.effect_count(), 1)


@unittest.skipUnless(os.name == "posix" and os.environ.get("OPTPILOT_TEST_DOCKER") == "1",
                     "opt-in actual isolated permission FunctionRef")
class RealProcedurePermissionTest(unittest.TestCase):
    def test_actual_permission_function_allows_one_effect_and_denies_other_request(self):
        from optpilot.docker_execution_backend import DockerExecutionBackend

        helper = ProcedureGatewayTest()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        source = helper.root / "permissions"
        source.mkdir()
        (source / "permission.py").write_text('''import json,sys
access=json.load(sys.stdin)
assert set(access)=={'principal','service','arguments'}
assert access['principal']['role']=='procedure'
print(json.dumps(access['service']=='read_definition' and access['arguments']['ref']=='allowed'))
''')
        document = deepcopy(helper.document)
        document["spec"]["permissions"] = {"source": freeze_directory(helper.store, source),
                                            "command": ["python3", "permission.py"]}
        version = register_definition(helper.store, document, artifact_id="real-permission")["ref"]
        backend = DockerExecutionBackend(helper.root / "docker-permission", resource_store=helper.store,
            image_id="sha256:e697c81897302a4c4333bade000d98038fbb21eb064f8ee1fd42d02ebcd9d337",
            timeout_seconds=5, max_output_bytes=4096)
        def cleanup():
            with backend.journal.database() as db:
                jobs = [json.loads(row[0]) for row in db.execute("SELECT data FROM jobs")]
            for job in jobs:
                if job.get("container_id"):
                    backend._command(["container", "rm", "--force", job["container_id"]])
        self.addCleanup(cleanup)
        resolution = procedure_service_resolution(helper.store, helper.services, evaluation_version=version,
                                                  permission_backend=backend)
        allocate_evaluation(helper.store, version, helper.runtime, run_id="real-permission")
        helper.actor = admit_evaluation(helper.store, "real-permission", resolution={"procedure_services": resolution})["procedure_run_id"]
        gateway = ProcedureServiceGateway(helper.store, "real-permission", helper.services, backend)
        for identity, ref, expected in (("allow", "allowed", "ok"), ("deny", "hidden", "rejected")):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                result = gateway.dispatch(helper.actor, helper.request(identity, params={"ref": ref}))
                if result["outcome"] != "unconfirmed":
                    break
                time.sleep(0.05)
            self.assertEqual(result["outcome"], expected, result)
        self.assertEqual(helper.effect_count(), 1)
        self.assertEqual(helper.handler_calls, 1)


if __name__ == "__main__":
    unittest.main()
