"""Trusted local coordinator for the initial fixed-value batch runtime.

One caller advances this coordinator at a time. Public requests stay in the Core
journal; provider transport and private acknowledgements have separate roles.
FunctionRefs run through the isolated function runtime, never as host callbacks.
"""

from __future__ import annotations

from concurrent.futures import TimeoutError
import json
from uuid import uuid4

from ._active_schemas import PENDING_CALL_INSPECTION_SQL
from ._batch_coordinator import committed_batch_receipt
from ._docker_execution_contract import MAX_SCORE_STDIN_BYTES
from ._evaluation_call_updates import reconcile_call_records, reconcile_call_request
from ._evaluation_calls import admit_value_submission, bind_call_arguments, prepare_call_submission, read_call
from ._evaluation_computations import admit_computation, read_computation
from ._evaluation_executions import read_execution
from ._evaluation_measurements import (
    bind_context_computation, confirm_control_change, finish_measurement, read_measurement,
    request_measurement_close, stage_control_change, start_measurement,
)
from ._evaluation_records import _value_issues, ingest_poll, read_connection, register_connection, register_message_stream
from ._evaluation_requests import _read_request, accept_request, lookup_request, reconcile_request
from ._evaluation_sources import _attach_source_snapshot, read_function_sources
from ._evaluation_store import fixed_definition, get_run, read_json, record_issue
from ._evaluation_wall_time import WallTimeAdmissionRejected, _require_time_left
from ._experiment_store import database, encode, transaction
from .function_runtime import resolve_function_runtime, run_computation


_CALL_TERMINAL = {"succeeded", "failed", "rejected", "cancelled"}


class BatchSourceUnavailable(ValueError):
    def __init__(self, source):
        super().__init__("Required initial sources are missing: " + encode(source["missing_error"]))
        self.source = source


class BatchMeasurementCoordinator:
    """Advance one Environment host using only the run's fixed definitions.

    ``host`` exposes provider_id, deployment, session_metadata and acknowledge;
    ``transport`` is its actual AdapterRuntime. Backend/provider startup and
    service authorization are owned by the enclosing Evaluation runner.
    """

    supports_preparation = False

    def __init__(self, store, run_id, *, environment_version, coordinator_id, host, transport, function_backend):
        self.store, self.run_id = store, run_id
        self.environment_version, self.coordinator_id = environment_version, coordinator_id
        self.host, self.transport, self.function_backend = host, transport, function_backend
        with database(store) as db:
            run = get_run(db, run_id)
            self.evaluation_version = run["evaluation_version"]
            self.evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
            if environment_version not in self.evaluation["environments"].values():
                raise ValueError("Coordinator Environment is outside this Evaluation.")
            self.environment = fixed_definition(db, environment_version, "Environment")["spec"]
        supported = (transport.environment_version == environment_version or
                     getattr(transport, "supports_environment", lambda _: False)(environment_version))
        if not supported or transport.binding != {
                "provider_id": host.provider_id, "deployment": host.deployment}:
            raise ValueError("Coordinator transport differs from the actual fixed host.")

    def dispatch(self, journal_id):
        request = lookup_request(self.store, journal_id)
        if request["terminal"] is not None:
            return request
        try:
            # An explicitly co-simulated advance includes all synchronous decisions
            # through this checkpoint. Do not poll its private journal mid-transaction.
            timeout = 900 if (getattr(self.host, "_simcraft_decisions", None) is not None
                              and request["method"] in {"advance", "open"}) else 5
            return self.transport.submit(journal_id, timeout=timeout).result(timeout + 1)
        except TimeoutError:
            return lookup_request(self.store, journal_id)

    def adapter_request(self, method, params, *, identity=None, parent=None, step=None, connection=None):
        identity = identity or ("batch:" + parent + ":" + step if parent else "batch-read:" + uuid4().hex)
        return accept_request(self.store, channel="adapter", scope_id="", request_id=identity, method=method,
            params=params, evaluation_run_id=self.run_id, environment_version=self.environment_version,
            connection_id=connection, parent_journal_id=parent, step_key=step)

    def open(self, service_journal_id):
        service = lookup_request(self.store, service_journal_id)
        if service["method"] != "open_system" or service["evaluation_run_id"] != self.run_id:
            raise ValueError("Expected this Evaluation's authorized open_system journal.")
        params = service["params"]
        if self.evaluation["environments"].get(params["environment"]) != self.environment_version:
            raise ValueError("open_system selected a different Environment.")
        description_request = self.adapter_request("describe", None, parent=service_journal_id, step="describe")
        description = self.dispatch(description_request["journal_id"])
        if description["terminal"] is None or description["terminal"]["outcome"] != "ok":
            return description["terminal"] or description["unconfirmed"]
        opened = self.adapter_request("open", {"mode": self.environment["mode"], "config": self.environment["config"],
            "initial": params["initial"], "events": params["events"]}, parent=service_journal_id, step="open")
        result = self.dispatch(opened["journal_id"])
        if result["terminal"] is None or result["terminal"]["outcome"] != "ok":
            return result["terminal"] or result["unconfirmed"]
        connection = register_connection(self.store, open_journal_id=opened["journal_id"],
            adapter_description=description["terminal"]["value"],
            resolution={"provider_id": self.host.provider_id, "deployment": self.host.deployment})
        metadata = self.host.session_metadata(connection["connection_id"])
        if (metadata["system_id"] != connection["system_id"] or metadata["coordinator_id"] != self.coordinator_id
                or metadata["provider_id"] != self.host.provider_id):
            raise ValueError("Host session metadata differs from its validated SystemSession.")
        self._register_provider_stream(connection["connection_id"], metadata["sender_id"])
        register_message_stream(self.store, connection_id=connection["connection_id"],
                                sender_id=self.core_sender(connection["connection_id"]), coordinator_id=self.coordinator_id)
        self.poll(connection["connection_id"])
        return result["terminal"]

    def _register_provider_stream(self, connection_id, sender_id):
        register_message_stream(self.store, connection_id=connection_id, sender_id=sender_id,
                                coordinator_id=self.coordinator_id)

    def core_sender(self, connection_id):
        return "core:" + self.run_id + ":" + connection_id

    def senders(self, connection_id):
        return [self.core_sender(connection_id), self.host.session_metadata(connection_id)["sender_id"]]

    def poll(self, connection_id, *, compact_callback=False):
        connection = read_connection(self.store, connection_id)
        if connection["environment_version"] != self.environment_version or connection["evaluation_run_id"] != self.run_id:
            raise ValueError("Cannot poll another Evaluation/Environment connection.")
        # Finish the original saved poll first. Cursor adoption and private ack
        # can each be replayed independently after a controller interruption.
        with database(self.store) as db:
            pending = db.execute("""SELECT journal_id FROM evaluation_requests
                WHERE channel='adapter' AND method='poll' AND connection_id=?
                AND json_type(progress_json,'$.record_ingestion') IS NULL
                AND (terminal_json IS NULL OR json_extract(terminal_json,'$.outcome')='ok')
                ORDER BY rowid LIMIT 1""", (connection_id,)).fetchone()
            if pending is None and (connection["disconnected_at"] is not None
                                    or connection["termination_confirmed_at"] is not None):
                # A closed connection cannot authorize a fresh read. Replay
                # its last committed poll to repair ack/prefix reconciliation
                # without inventing a newer boundary or losing original work.
                pending = db.execute("""SELECT journal_id FROM evaluation_requests
                    WHERE channel='adapter' AND method='poll' AND connection_id=?
                    AND json_type(progress_json,'$.record_ingestion') IS NOT NULL
                    ORDER BY rowid DESC LIMIT 1""", (connection_id,)).fetchone()
                if pending is None:
                    return None
        request = lookup_request(self.store, pending[0]) if pending else self.adapter_request(
            "poll", {"connection_id": connection_id, "after": connection["poll_cursor"], "limit": 100}, connection=connection_id)
        result = self.dispatch(request["journal_id"])
        if result["terminal"] is None or result["terminal"]["outcome"] != "ok":
            return None
        receipt = ingest_poll(self.store, poll_journal_id=request["journal_id"], coordinator_id=self.coordinator_id,
                              compact_callback=compact_callback)
        if compact_callback:
            self.acknowledge_poll(request["journal_id"], compact_callback=True)
        else:
            self.acknowledge_poll(request["journal_id"])
        # Select unlinked records within the cut. This also repairs a crash
        # after an earlier poll committed, without re-reading every old call.
        with database(self.store) as db:
            unlinked = {}
            for row in db.execute("""SELECT c.call_id,r.record_id FROM evaluation_calls c
                JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id
                JOIN evaluation_message_records r ON r.call_id=c.call_id
                WHERE m.connection_id=? AND r.system_id=? AND r.position<=?
                  AND NOT EXISTS (SELECT 1 FROM json_each(c.record_ids_json) item WHERE item.value=r.record_id)
                ORDER BY c.call_id,r.position""",
                (connection_id, connection["system_id"], receipt["ingestion_boundary"]["position"])):
                unlinked.setdefault(row["call_id"], []).append(row["record_id"])
        for call_id, relevant in unlinked.items():
            if read_call(self.store, call_id)["adapter_journal_id"] is not None:
                reconcile_call_records(self.store, call_id, relevant, coordinator_id=self.coordinator_id)
        return receipt["ingestion_boundary"]

    def acknowledge_poll(self, journal_id):
        self.host.acknowledge(committed_batch_receipt(self.store, journal_id, provider_id=self.host.provider_id,
            deployment=self.host.deployment, coordinator_id=self.coordinator_id))

    def function(self, *, cause, purpose, owner, pointer, input_factory, journal_id=None, source_measurement_id=None):
        with database(self.store) as db:
            existing = db.execute("SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                                  (self.run_id, cause)).fetchone()
        if existing:
            computation = read_computation(self.store, existing[0])
            if (computation["purpose"], computation["owner_version"], computation["function_pointer"], computation["cause_journal_id"]) != (
                    purpose, owner, pointer, journal_id):
                raise ValueError("Existing computation has different immutable ownership.")
        else:
            value = input_factory()
            # A Score can receive the complete record window for several measurements.
            score_limit = {"max_input_bytes": MAX_SCORE_STDIN_BYTES} if purpose == "score" else {}
            resolution = resolve_function_runtime(self.store, self.run_id, owner_version=owner, function_pointer=pointer,
                                                   input=value, backend=self.function_backend, **score_limit)
            computation = admit_computation(self.store, self.run_id, purpose=purpose, owner_version=owner,
                function_pointer=pointer, cause_key=cause, input=value, resolution=resolution, cause_journal_id=journal_id,
                source_measurement_id=source_measurement_id)
        return run_computation(self.store, computation["computation_id"], backend=self.function_backend)

    def _definitions(self, measurement):
        with database(self.store) as db:
            instance = fixed_definition(db, measurement["task_instance_version"], "TaskInstance")["spec"]
            task = fixed_definition(db, instance["task"], "Task")["spec"]
            candidate = fixed_definition(db, measurement["candidate_version"], "Candidate")["spec"]
        return instance, task, next(item for item in candidate["implementations"] if item["task"] == instance["task"])

    def _control(self, measurement, assignment, active):
        journal_id = assignment["pending_journal_id"]
        if journal_id is None and assignment["active"] == active:
            return True
        if journal_id is None:
            request = self.adapter_request("set_access", {"connection_id": measurement["connection_id"],
                "assignment_id": assignment["assignment_id"], "expected_revision": assignment["revision"],
                "active": active, "control": assignment["control"]},
                identity="batch:control:" + assignment["assignment_id"] + ":" + str(assignment["revision"] + 1),
                connection=measurement["connection_id"])
            journal_id = request["journal_id"]
            try:
                stage_control_change(self.store, assignment["assignment_id"], adapter_journal_id=journal_id,
                                     coordinator_id=self.coordinator_id)
            except WallTimeAdmissionRejected as error:
                # Staging failed before dispatch. Complete just this local
                # request so the later cleanup cannot wait for an absent effect.
                reconcile_request(self.store, journal_id, {"outcome": "rejected", "error": {
                    "code": "budget_exhausted", "message": str(error), "details": None}})
                raise
        self.dispatch(journal_id)
        self.poll(measurement["connection_id"])
        self.dispatch(journal_id)  # Same ID acquires its post-transition receipt.
        result = confirm_control_change(self.store, adapter_journal_id=journal_id, coordinator_id=self.coordinator_id)
        current = next(item for item in read_measurement(self.store, measurement["measurement_id"])["assignments"]
                       if item["assignment_id"] == assignment["assignment_id"])
        terminal = lookup_request(self.store, journal_id)["terminal"]
        if active and terminal is not None and terminal["outcome"] in ("rejected", "unsupported", "failed"):
            self._fail(measurement, {"reason": "Control acquisition failed.", "adapter_journal_id": journal_id})
        return result["confirmed"] and current["active"] == active and current["pending_journal_id"] is None

    def _source_input(self, measurement, *, slot, boundary, index=None):
        context = {"measurement_id": measurement["measurement_id"], "measurement_start": measurement["start"],
                   "measurement_end": None, "read_at": boundary, "interval": {"start": boundary, "end": boundary}}
        source = read_function_sources(self.store, measurement["measurement_id"], slot=slot, context=context,
                                        sender_ids=self.senders(measurement["connection_id"]), condition_index=index)
        if source["missing_error"]:
            raise BatchSourceUnavailable(source)
        return source["input"]

    def _advance_background_programs(self, measurement, programs):
        raise ValueError("This runner cannot open BackgroundProgram channels.")

    def _close_background_programs(self, measurement):
        raise ValueError("This runner cannot close BackgroundProgram channels.")

    def advance(self, measurement_id, *, include_execution_use=True):
        try:
            return self._advance(measurement_id, include_execution_use=include_execution_use)
        except BatchSourceUnavailable as error:
            measurement = read_measurement(self.store, measurement_id)
            return self._fail(measurement, {"reason": str(error), "sources": error.source})
        except WallTimeAdmissionRejected:
            return request_measurement_close(self.store, measurement_id, "budget", coordinator_id=self.coordinator_id)

    def _fail(self, measurement, evidence):
        evidence = {"measurement_id": measurement["measurement_id"], **evidence}
        with database(self.store) as db, transaction(db):
            previous = db.execute("SELECT issues_json FROM evaluation_measurements WHERE measurement_id=?",
                                  (measurement["measurement_id"],)).fetchone()
            identifiers = json.loads(previous[0])
            matching = None
            for identifier in identifiers:
                row = db.execute("SELECT kind,evidence_blob FROM evaluation_evidence_issues WHERE issue_id=?", (identifier,)).fetchone()
                if row and row["kind"] == "batch_measurement_failure" and read_json(db, row["evidence_blob"]) == evidence:
                    matching = identifier
            if matching is None:
                if "sources" in evidence:
                    _attach_source_snapshot(db, measurement["measurement_id"], evidence["sources"])
                identifier = record_issue(db, "batch_measurement_failure", evidence, evaluation_run_id=self.run_id,
                                          system_id=measurement["system_id"])
                db.execute("UPDATE evaluation_measurements SET issues_json=? WHERE measurement_id=?",
                           (encode([*identifiers, identifier]), measurement["measurement_id"]))
        return request_measurement_close(self.store, measurement["measurement_id"], "failed", coordinator_id=self.coordinator_id)

    def _advance(self, measurement_id, *, include_execution_use):
        measurement = read_measurement(self.store, measurement_id, include_execution_use=include_execution_use)
        if measurement["evaluation_run_id"] != self.run_id or measurement["environment_version"] != self.environment_version:
            raise ValueError("Measurement belongs to another coordinator.")
        if measurement["status"] in ("completed", "failed", "cancelled", "unsupported"):
            return measurement
        if measurement["status"] != "closing" and any(
                item["meter"] == "wall_time_seconds" and item["enforcement"] == "hard"
                for item in self.evaluation["budget"]["limits"]):
            with database(self.store) as db:
                db.execute("BEGIN")
                _require_time_left(db, self.run_id, [measurement["participant"]])
        instance, task, implementation = self._definitions(measurement)
        if measurement["status"] == "preparing":
            preparation = instance["background"]["prepare"]
            if preparation:
                from ._background_preparation import advance_preparations

                if not self.supports_preparation:
                    return self._fail(measurement, {"reason": "This runtime does not support Background.prepare."})
                if not advance_preparations(self, measurement, preparation):
                    return read_measurement(self.store, measurement_id)
                measurement = read_measurement(self.store, measurement_id)
            if instance["background"]["programs"]:
                if not self._advance_background_programs(measurement, instance["background"]["programs"]):
                    return read_measurement(self.store, measurement_id)
                measurement = read_measurement(self.store, measurement_id)
            for assignment in measurement["assignments"]:
                if not assignment["source_key"].startswith("candidate:"):
                    continue
                if not self._control(measurement, assignment, True):
                    return read_measurement(self.store, measurement_id)
            checks = []
            for index, _ in enumerate(instance["background"]["checks"]):
                boundary = self.poll(measurement["connection_id"])
                if boundary is None:
                    return read_measurement(self.store, measurement_id)
                result = self.function(cause=f"measurement:{measurement_id}:check:{index}", purpose="initial_check",
                    owner=measurement["task_instance_version"], pointer=f"/spec/background/checks/{index}/compute",
                    source_measurement_id=measurement_id,
                    input_factory=lambda: self._source_input(measurement, slot="initial_check", boundary=boundary, index=index))
                if result["finished_at"] is None:
                    return read_measurement(self.store, measurement_id)
                if result["error"] is not None or result.get("output") is not True:
                    reason = ("Initial ConditionCheck did not hold."
                              if result["error"] is None and result.get("output") is False
                              else "Initial ConditionCheck could not be confirmed.")
                    return self._fail(measurement, {"reason": reason, "computation_id": result["computation_id"],
                                                    "condition_index": index})
                checks.append(result["computation_id"])
            boundary = self.poll(measurement["connection_id"])
            if boundary is None:
                return read_measurement(self.store, measurement_id)
            boundary = self._measurement_boundary(measurement, task, boundary)
            if boundary is None:
                return read_measurement(self.store, measurement_id)
            measurement = start_measurement(self.store, measurement_id, coordinator_id=self.coordinator_id,
                                            boundary=boundary, condition_computation_ids=checks)
        if measurement["status"] == "running" and measurement["context_computation_id"] is None:
            result = self.function(cause="measurement:" + measurement_id + ":context", purpose="context",
                owner=instance["task"], pointer="/spec/context/project",
                source_measurement_id=measurement_id,
                input_factory=lambda: self._source_input(measurement, slot="context", boundary=measurement["start"]))
            if result["finished_at"] is None:
                return read_measurement(self.store, measurement_id)
            if result["error"] is not None:
                return request_measurement_close(self.store, measurement_id, "failed", coordinator_id=self.coordinator_id)
            issues = _value_issues(result["output"], task["context"]["schema"], "Task.context output")
            if issues:
                return self._fail(measurement, {"reason": "Task.context output does not satisfy its schema.",
                                                "computation_id": result["computation_id"], "issues": issues})
            measurement = bind_context_computation(self.store, measurement_id, result["computation_id"], coordinator_id=self.coordinator_id)
        if measurement["status"] == "running":
            for assignment in measurement["assignments"]:
                if not assignment["source_key"].startswith("candidate:"):
                    continue
                binding = implementation["bindings"][assignment["source_key"].removeprefix("candidate:")]
                self._binding(measurement, assignment, binding, instance, task)
        elif measurement["status"] == "closing":
            for assignment in measurement["assignments"]:
                if not self._control(measurement, assignment, False):
                    return read_measurement(self.store, measurement_id)
            if instance["background"]["prepare"]:
                from ._background_preparation import settle_preparation_permissions

                if not settle_preparation_permissions(self, measurement):
                    return read_measurement(self.store, measurement_id)
            if instance["background"]["programs"]:
                if not self._close_background_programs(measurement):
                    return read_measurement(self.store, measurement_id)
                measurement = read_measurement(self.store, measurement_id)
            if instance["background"]["checks"] and not self._settle_initial_checks(measurement):
                return read_measurement(self.store, measurement_id)
            boundary = self.poll(measurement["connection_id"])
            if boundary is not None:
                boundary = self._measurement_boundary(measurement, task, boundary)
            if boundary is not None:
                return self._finish_after_control(measurement, task, boundary, checks=instance["background"]["checks"])
        return read_measurement(self.store, measurement_id, include_execution_use=include_execution_use)

    def _measurement_boundary(self, measurement, task, boundary):
        return boundary

    def _settle_initial_checks(self, measurement):
        with database(self.store) as db:
            pending = [row[0] for row in db.execute("""SELECT computation_id FROM evaluation_computations
                WHERE purpose='initial_check' AND finished_at IS NULL
                AND computation_id IN (SELECT value FROM json_each(?)) ORDER BY rowid""",
                (encode(measurement["condition_records"]),))]
        for computation_id in pending:
            result = run_computation(self.store, computation_id, backend=self.function_backend)
            if result["finished_at"] is None:
                return False
        return True

    def _finish_after_control(self, measurement, task, boundary, *, checks):
        return finish_measurement(self.store, measurement["measurement_id"], coordinator_id=self.coordinator_id,
                                  boundary=boundary if measurement["start"] is not None else None)

    def _binding(self, measurement, assignment, binding, instance, task):
        submission = {"type": "submit_value", "submission_id": "batch:on-start:" + assignment["assignment_id"],
                      "measurement_id": measurement["measurement_id"], "decision": binding["decision"],
                      "operation": binding["invoke"]["operation"], "value": binding["value"]}
        call = admit_value_submission(self.store, assignment["actor_run_id"], submission, coordinator_id=self.coordinator_id)
        if call["state"]["status"] in _CALL_TERMINAL:
            return
        decision = task["decisions"][binding["decision"]]
        pointer = "/spec/decisions/" + binding["decision"].replace("~", "~0").replace("/", "~1")
        if call["arguments_blob"] is None:
            computation_id = None
            if "map" in decision:
                mapped = self.function(cause="call:" + call["call_id"] + ":map", purpose="call_map", owner=instance["task"],
                    pointer=pointer + "/map", input_factory=lambda: {"operation": call["operation"], "value": binding["value"],
                                                                    "request": None, "parameters": instance["parameters"]})
                if mapped["finished_at"] is None:
                    return
                computation_id = mapped["computation_id"]
            call = bind_call_arguments(self.store, call["call_id"], map_computation_id=computation_id, coordinator_id=self.coordinator_id)
        if call["state"]["status"] in _CALL_TERMINAL:
            return
        if call["adapter_journal_id"] is None:
            scope = self.function(cause="call:" + call["call_id"] + ":scope", purpose="call_scope", owner=instance["task"],
                pointer=pointer + "/arguments_scope", input_factory=lambda: {"operation": call["operation"], "arguments": call["arguments"],
                                                                           "request": None, "parameters": instance["parameters"]})
            if scope["finished_at"] is None:
                return
            permission = self.function(cause="call:" + call["call_id"] + ":permissions", purpose="call_permissions",
                owner=self.evaluation_version, pointer="/spec/permissions", input_factory=lambda: {
                    "principal": call["principal"], "service": "submit_value",
                    "arguments": {key: value for key, value in submission.items() if key != "type"}})
            if permission["finished_at"] is None:
                return
            call = prepare_call_submission(self.store, call["call_id"], scope_computation_id=scope["computation_id"],
                permissions_computation_id=permission["computation_id"], coordinator_id=self.coordinator_id,
                sender_id=self.core_sender(measurement["connection_id"]))
        if call["adapter_journal_id"] is not None:
            reply = self.dispatch(call["adapter_journal_id"])
            if reply["terminal"] is not None or reply["unconfirmed"] is not None:
                reconcile_call_request(self.store, call["call_id"], adapter_journal_id=call["adapter_journal_id"], coordinator_id=self.coordinator_id)

    def refresh_calls(self, connection_id, *, poll_after=True):
        # Use one read snapshot to find work. The request and call ledger APIs
        # still verify the selected identities and apply their original receipts.
        with database(self.store) as db:
            db.execute("BEGIN")
            pending = [row[0] for row in db.execute(f"""SELECT journal_id FROM evaluation_requests
                WHERE evaluation_run_id=? AND connection_id=? AND {PENDING_CALL_INSPECTION_SQL}
                ORDER BY rowid""", (self.run_id, connection_id))]
            inspections_by_call = {}
            for identity in pending:
                request = _read_request(db, identity)
                inspections_by_call.setdefault(request["params"]["call_id"], []).append(request)
            calls = [row[0] for row in db.execute("""SELECT c.call_id FROM evaluation_calls c
                JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id
                JOIN evaluation_requests s ON s.channel='adapter' AND s.request_id='call:' || c.call_id || ':submit'
                WHERE m.connection_id=? AND (
                    c.call_id IN (SELECT value FROM json_each(?))
                    OR s.terminal_json IS NULL
                    OR json_extract(s.progress_json,'$.call_reconciliation.observations[#-1].response_kind')
                        IS NOT json_extract(s.terminal_json,'$.outcome')
                    OR COALESCE(json_extract(c.state_json,'$.status'),'') NOT IN ('succeeded','failed','rejected','cancelled')
                    OR json_extract(c.state_json,'$.uncertainty') IS NOT 0
                    OR COALESCE(json_extract(c.state_json,'$.result_status'),'pending') IN ('pending','incomplete')
                    OR EXISTS (
                        SELECT 1 FROM json_each(c.execution_ids_json) link
                        LEFT JOIN evaluation_executions e ON e.execution_id=link.value
                        WHERE COALESCE(json_extract(e.state_json,'$.status'),'') NOT IN ('succeeded','failed','rejected','cancelled')
                           OR json_extract(e.state_json,'$.uncertainty') IS NOT 0
                           OR COALESCE(json_extract(e.result_json,'$.status'),'pending') IN ('pending','incomplete')
                    ))""", (connection_id, encode(list(inspections_by_call))))]
        for call_id in calls:
            call = read_call(self.store, call_id)
            state = call["state"]
            if call["adapter_journal_id"] is None:
                continue
            # A business terminal record does not finish its original method
            # reply. Recover that receipt even when there is no native execution
            # link (for example a callback model with durable internal state).
            original = lookup_request(self.store, call["adapter_journal_id"])
            applied = original["progress"].get("call_reconciliation", {}).get("observations", [])
            if original["terminal"] is None:
                reply = self.dispatch(original["journal_id"])
            elif not applied or applied[-1]["response_kind"] != original["terminal"]["outcome"]:
                # The transport may have persisted its reply before this
                # controller could apply it to the call.
                reply = original
            else:
                reply = None
            if reply is not None:
                if reply["terminal"] is not None or reply["unconfirmed"] is not None:
                    reconcile_call_request(self.store, call_id, adapter_journal_id=original["journal_id"], coordinator_id=self.coordinator_id)
                call = read_call(self.store, call_id)
                state = call["state"]
            inspections = inspections_by_call.get(call_id, ())
            for request in inspections:
                reply = request if request["terminal"] is not None else self.dispatch(request["journal_id"])
                if reply["terminal"] is not None or reply["unconfirmed"] is not None:
                    reconcile_call_request(self.store, call_id, adapter_journal_id=request["journal_id"], coordinator_id=self.coordinator_id)
            if inspections:
                call = read_call(self.store, call_id)
                state = call["state"]
            if (state["status"] in _CALL_TERMINAL and not state["uncertainty"]
                    and state["result_status"] not in ("pending", "incomplete")):
                # A failed business call correctly exposes no business result,
                # while its native diagnostics or physical state can still need
                # reconciliation. Keep querying those original executions.
                executions = [read_execution(self.store, identity) for identity in call["execution_ids"]]
                if all(item["state"]["status"] in _CALL_TERMINAL and not item["state"]["uncertainty"]
                       and item["result"]["status"] not in ("pending", "incomplete") for item in executions):
                    continue
            if not inspections:
                request = self.adapter_request("inspect_call", {"connection_id": connection_id, "call_id": call_id}, connection=connection_id)
                reply = self.dispatch(request["journal_id"])
                if reply["terminal"] is not None or reply["unconfirmed"] is not None:
                    reconcile_call_request(self.store, call_id, adapter_journal_id=request["journal_id"], coordinator_id=self.coordinator_id)
        return self.poll(connection_id) if poll_after else None
