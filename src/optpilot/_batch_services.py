"""Replay-safe procedure handlers for the initial single-system batch runner.

The enclosing ProcedureServiceGateway authorizes every invocation. This module
owns the concrete service effects; it does not grant access on its own.
"""

from __future__ import annotations

from ._evaluation_calls import read_call
from ._evaluation_lifecycle import finish_candidate_close, request_candidate_close
from ._evaluation_measurements import (
    MeasurementRejected, MeasurementSubmissionConflict, admit_measurement, read_measurement, read_measurement_summary,
    request_measurement_close,
)
from ._evaluation_records import _record_view, close_connection, read_connection
from ._evaluation_requests import lookup_request
from ._evaluation_results import ScoreRejected, admit_score, finish_score
from ._evaluation_sources import score_source_resolver
from ._evaluation_store import fixed_definition, get_run
from ._experiment_store import database, encode
from ._procedure_contract import MEASUREMENT_SUMMARY_VIEW
from .definition_store import _read_record
from .evaluation_ledger import admit_candidate, read_actor


def _object(properties, required=None):
    return {"type": "object", "properties": properties, "required": list(properties) if required is None else required,
            "additionalProperties": False}


def _ok(value):
    return {"outcome": "ok", "value": value}


def _pending(message):
    return {"outcome": "unconfirmed", "error": {"code": "pending", "message": message, "details": None}}


class BatchProcedureServices:
    """Concrete handlers for one serial trusted coordinator.

    The initial batch measure call replies after all fixed on_start calls settle.
    It does not infer measurement completion: the procedure still requests the
    interval end, waits for confirmed revocation, and asks for a Score separately.
    """

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.store, self.run_id = coordinator.store, coordinator.run_id

    def definitions(self):
        from .procedure_services import ProcedureService

        string = {"type": "string"}
        nonempty = {"type": "string", "minLength": 1}
        ids = {"type": "array", "items": nonempty, "uniqueItems": True}
        measure = _object({"submission_id": nonempty, "participant": string, "purpose": {"enum": ["final", "auxiliary"]},
            "candidate_run_id": nonempty, "instance": nonempty, "connection_id": nonempty,
            "control": {"type": "object", "additionalProperties": True}},
            ["submission_id", "participant", "purpose", "candidate_run_id", "instance", "connection_id"])
        declarations = {
            "open_system": (_object({"environment": string, "initial": True, "events": {"type": "array", "items": string, "uniqueItems": True}}), True),
            "start_candidate": (_object({"participant": string, "candidate": nonempty, "task": nonempty}), nonempty),
            "measure": (_object({"request": measure}), nonempty),
            "get_measurement": (_object({"measurement_id": nonempty, "view": {"const": MEASUREMENT_SUMMARY_VIEW}},
                                        ["measurement_id"]), True),
            "end_measurement": (_object({"measurement_id": nonempty, "reason": {"enum": ["procedure", "cancelled"]}}), {"type": "null"}),
            "score": (_object({"measurement_ids": {**ids, "minItems": 1}}), True),
            "close_candidate": (_object({"candidate_run_id": nonempty}), {"type": "null"}),
            "close_system": (_object({"connection_id": nonempty, "action": {"enum": ["disconnect", "terminate"]}}),
                             _object({"disconnected": {"type": "boolean"}, "terminated": {"type": "boolean"}})),
            "read_definition": (_object({"ref": nonempty}), True),
            "read_record": (_object({"record_ids": ids}), {"type": "array"}),
            "get_program": (_object({"run_id": nonempty}), True),
        }
        return {name: ProcedureService(params_schema=params, result_schema=result, handler=getattr(self, name),
            revision="m2-batch-v1", binding={"environment_version": self.coordinator.environment_version})
            for name, (params, result) in declarations.items()}

    def _check(self, store, journal_id, params, method):
        request = lookup_request(store, journal_id)
        if (request["evaluation_run_id"] != self.run_id or request["channel"] != "service"
                or request["method"] != method or encode(request["params"]) != encode(params)):
            raise ValueError("Concrete handler requires its original authorized procedure request.")
        return request

    def _measurement(self, identity, *, summary=False):
        read = read_measurement_summary if summary else read_measurement
        measurement = read(self.store, identity)
        if measurement["evaluation_run_id"] != self.run_id or measurement["environment_version"] != self.coordinator.environment_version:
            raise ValueError("Measurement is outside this batch Evaluation.")
        return measurement

    def open_system(self, store, journal_id, params):
        self._check(store, journal_id, params, "open_system")
        with database(store) as db:
            another = db.execute("""SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id=? AND channel='adapter'
                AND method='open' AND parent_journal_id<>? LIMIT 1""", (self.run_id, journal_id)).fetchone()
        if another:
            return {"outcome": "unsupported", "error": {"code": "one_system", "message": "This batch run uses one created system.", "details": None}}
        return self.coordinator.open(journal_id) or _pending("System opening is still being confirmed.")

    def start_candidate(self, store, journal_id, params):
        self._check(store, journal_id, params, "start_candidate")
        result = admit_candidate(store, self.run_id, params["participant"], params["candidate"], params["task"],
                                 candidate_run_id="candidate:" + journal_id)
        return _ok(result["id"])

    def measure(self, store, journal_id, params):
        self._check(store, journal_id, params, "measure")
        try:
            measurement = admit_measurement(store, service_journal_id=journal_id, coordinator_id=self.coordinator.coordinator_id,
                                            reply_when_admitted=False)
        except MeasurementSubmissionConflict as conflict:
            return conflict.result
        except MeasurementRejected as error:
            return {"outcome": "rejected", "error": {"code": "measurement_rejected", "message": str(error), "details": None}}
        measurement = self.coordinator.advance(measurement["measurement_id"])
        if measurement["status"] in ("failed", "unsupported", "cancelled", "completed", "closing"):
            return _ok(measurement["measurement_id"])
        if measurement["status"] != "running" or measurement["context_computation_id"] is None:
            return _pending("Batch measurement initialization is in progress.")
        self.coordinator.refresh_calls(measurement["connection_id"])
        with database(store) as db:
            identifiers = [row[0] for row in db.execute("SELECT call_id FROM evaluation_calls WHERE measurement_id=?", (measurement["measurement_id"],))]
        calls = [read_call(store, identity) for identity in identifiers]
        if len(calls) != len(measurement["assignments"]) or any(
                call["state"]["status"] not in ("succeeded", "rejected", "failed", "cancelled")
                or call["state"]["uncertainty"] or call["state"]["result_status"] == "pending" for call in calls):
            return _pending("Original batch calls are still executing or acquiring their results.")
        return _ok(measurement["measurement_id"])

    def get_measurement(self, store, journal_id, params):
        self._check(store, journal_id, params, "get_measurement")
        if params.get("view") == MEASUREMENT_SUMMARY_VIEW:
            summary = self._measurement(params["measurement_id"], summary=True)
            return _ok({key: summary[key] for key in ("measurement_id", "status", "start", "end") if key in summary})
        measurement = self._measurement(params["measurement_id"])
        fields = ("measurement_id", "task_instance", "participant", "purpose", "candidate", "candidate_run_id",
                  "connection_id", "environment", "system_id", "status", "condition_records", "record_ids", "execution_use", "issues")
        result = {field: measurement[field] for field in fields}
        for field in ("start", "end", "trial_submission_id"):
            if measurement.get(field) is not None:
                result[field] = measurement[field]
        return _ok(result)

    def end_measurement(self, store, journal_id, params):
        self._check(store, journal_id, params, "end_measurement")
        measurement = self._measurement(params["measurement_id"])
        request_measurement_close(store, measurement["measurement_id"], params["reason"], coordinator_id=self.coordinator.coordinator_id)
        return _ok(None)

    def score(self, store, journal_id, params):
        self._check(store, journal_id, params, "score")
        measurements = [self._measurement(identity) for identity in params["measurement_ids"]]
        resolver = score_source_resolver(senders_by_measurement={item["measurement_id"]: self.coordinator.senders(item["connection_id"])
                                                                for item in measurements})
        try:
            score = admit_score(store, journal_id, resolve_sources=resolver)
        except ScoreRejected as error:
            return error.result
        if score["result"] is not None:
            return _ok(score["result"])
        with database(store) as db:
            instance = fixed_definition(db, score["task_instance_version"], "TaskInstance")["spec"]
        computation = self.coordinator.function(cause="score:" + score["score_id"] + ":compute", purpose="score",
            owner=instance["task"], pointer="/spec/score/compute", input_factory=lambda: score["input"], journal_id=journal_id)
        if computation["finished_at"] is None:
            return _pending("The original Score computation is still running.")
        result = {"score_id": score["score_id"], "measurement_ids": score["measurement_ids"]}
        if computation["error"] is not None:
            error = computation["error"]
            message = error if isinstance(error, str) else error.get("message") if isinstance(error, dict) else None
            result.update(status="failed", error=message if isinstance(message, str) else encode(error))
        else:
            result.update(status="complete", value=computation["output"])
        return _ok(finish_score(store, score["score_id"], result, computation_id=computation["computation_id"])["result"])

    def close_candidate(self, store, journal_id, params):
        self._check(store, journal_id, params, "close_candidate")
        request_candidate_close(store, journal_id)
        return _ok(None)

    def close_system(self, store, journal_id, params):
        self._check(store, journal_id, params, "close_system")
        connection = read_connection(store, params["connection_id"])
        if connection["evaluation_run_id"] != self.run_id or connection["environment_version"] != self.coordinator.environment_version:
            raise ValueError("System connection is outside this batch Evaluation.")
        with database(store) as db:
            active = db.execute("""SELECT 1 FROM evaluation_measurements WHERE connection_id=?
                AND status IN ('preparing','running','closing') LIMIT 1""", (connection["connection_id"],)).fetchone()
        if active:
            return _pending("Measurements must confirm control revocation before closing this batch system.")
        self.coordinator.refresh_calls(connection["connection_id"])
        request = self.coordinator.adapter_request("close", params, parent=journal_id, step="close", connection=connection["connection_id"])
        result = self.coordinator.dispatch(request["journal_id"])
        if result["terminal"] is None:
            return result["unconfirmed"] or _pending("System closure is still being confirmed.")
        if result["terminal"]["outcome"] == "ok":
            if connection["disconnected_at"] is None:
                self.coordinator.poll(connection["connection_id"])
            close_connection(store, close_journal_id=request["journal_id"], coordinator_id=self.coordinator.coordinator_id)
        return result["terminal"]

    def read_definition(self, store, journal_id, params):
        self._check(store, journal_id, params, "read_definition")
        with database(store) as db:
            db.execute("BEGIN")
            pending, seen, found = [self.coordinator.evaluation_version], set(), None
            while pending:
                ref = pending.pop()
                if ref in seen:
                    continue
                seen.add(ref)
                record = _read_record(db, ref)[1]
                if ref == params["ref"]:
                    found = record["document"]["spec"]
                pending.extend(record["dependencies"])
            if found is None:
                from ._evaluation_candidate_selection import _candidate_origin

                run = get_run(db, self.run_id)
                evaluation = fixed_definition(db, self.coordinator.evaluation_version, "Evaluation")["spec"]
                if any(_candidate_origin(db, run, participant, params["ref"]) is not None
                       for participant in evaluation["participants"]):
                    found = fixed_definition(db, params["ref"], "Candidate")["spec"]
            if found is None:
                return {"outcome": "rejected", "error": {"code": "definition_unavailable",
                    "message": "Definition is outside this Evaluation's authorized definitions.", "details": None}}
        return _ok(found)

    def read_record(self, store, journal_id, params):
        self._check(store, journal_id, params, "read_record")
        result = []
        with database(store) as db:
            db.execute("BEGIN")
            connections = db.execute("SELECT connection_id,system_id FROM evaluation_connections WHERE evaluation_run_id=? AND environment_version=?",
                                     (self.run_id, self.coordinator.environment_version)).fetchall()
            allowed = {(item["system_id"], sender) for item in connections for sender in self.coordinator.senders(item["connection_id"])}
            for identity in params["record_ids"]:
                row = db.execute("SELECT * FROM evaluation_message_records WHERE record_id=?", (identity,)).fetchone()
                if row is None or (row["system_id"], row["sender_id"]) not in allowed:
                    raise ValueError("Record is outside this Evaluation's collected message streams.")
                result.append(_record_view(db, row))
        return _ok(result)

    def get_program(self, store, journal_id, params):
        self._check(store, journal_id, params, "get_program")
        actor = read_actor(store, params["run_id"])
        if actor["evaluation_run_id"] != self.run_id or actor["managed"]:
            raise ValueError("get_program requires an actual program in this Evaluation.")
        if actor["state"] is None:
            return _pending("No program execution observation has been confirmed yet.")
        return _ok(actor["state"])

    def tick(self):
        with database(self.store) as db:
            measurements = [row[0] for row in db.execute("""SELECT measurement_id FROM evaluation_measurements
                WHERE evaluation_run_id=? AND status IN ('preparing','running','closing') ORDER BY rowid""", (self.run_id,))]
            candidates = [row[0] for row in db.execute("""SELECT id FROM evaluation_candidate_runs WHERE evaluation_run_id=?
                AND close_requested_at IS NOT NULL AND closed_at IS NULL ORDER BY rowid""", (self.run_id,))]
        for identity in measurements:
            self.coordinator.advance(identity)
        for identity in candidates:
            try:
                finish_candidate_close(self.store, identity)
            except ValueError:
                # The original close request is acknowledged separately from
                # confirmed control/measurement cleanup, which can still run.
                continue
