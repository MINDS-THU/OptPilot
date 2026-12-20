"""Procedure services for the bounded request/response Evaluation runtime."""

from dataclasses import replace
import time

from ._active_schemas import UNSETTLED_ADAPTER_ADVANCE_SQL
from ._batch_services import BatchProcedureServices, _object, _ok, _pending
from ._candidate_execution import CandidateStartUnavailable
from ._evaluation_budget_reservations import BudgetAdmissionRejected
from ._evaluation_lifecycle import finish_candidate_close
from ._evaluation_measurements import MeasurementRejected, MeasurementSubmissionConflict, admit_measurement
from ._adapter_transport_contracts import validate_params
from ._evaluation_records import read_connection
from ._evaluation_requests import lookup_request, save_request_progress
from ._evaluation_schedules import _system_advance_plan, _system_stop
from ._evaluation_system_requests import UnsupportedTransfer, assign_system_request, list_system_requests
from ._experiment_store import database
from .sdk.protocol import error_result
from .evaluation_ledger import read_candidate_run
from .procedure_services import ProcedureService


class InteractionProcedureServices(BatchProcedureServices):
    def __init__(self, coordinator, *, generators=None):
        super().__init__(coordinator)
        self.generators = generators

    def definitions(self):
        definitions = {name: replace(service, revision="pr06-interaction-v1")
                       for name, service in super().definitions().items()}
        identity = {"type": "string", "minLength": 1}
        target = _object({"measurement_id": identity, "role": {"const": "candidate"}, "decision": {"type": "string"}})
        extra = {
            "list_requests": (_object({"connection_id": identity}), {"type": "array"}),
            "assign_request": (_object({"connection_id": identity, "request_id": identity,
                "expected_revision": {"type": "integer", "minimum": 0}, "target": {"oneOf": [target, {"type": "null"}]}}), True),
            "advance_system": (_object({"connection_id": identity, "until": {"oneOf": [
                _object({"seconds": {"type": "number", "exclusiveMinimum": 0}}),
                _object({"next_event": {"const": True}}),
                _object({"from_system_time": {"type": "number"}, "to_system_time": {"type": "number"}})]}}), True),
        }
        definitions.update({name: ProcedureService(params_schema=params, result_schema=result, handler=getattr(self, name),
            revision="pr06-interaction-v1", binding={"environment_version": self.coordinator.environment_version})
            for name, (params, result) in extra.items()})
        if self.generators is not None:
            from ._evaluation_trial_completion import TrialProcedureServices

            measure = definitions["measure"]
            request = measure.params_schema["properties"]["request"]
            properties = {**request["properties"], "purpose": {"enum": ["final", "auxiliary", "trial"]},
                          "trial_submission_id": identity}
            measure_request = {**request, "properties": properties,
                "if": {"properties": {"purpose": {"const": "trial"}}},
                "then": {"required": ["trial_submission_id"]}, "else": {"not": {"required": ["trial_submission_id"]}}}
            definitions["measure"] = replace(measure, params_schema=_object({"request": measure_request}),
                                              revision="pr08-interaction-v1")
            definitions.update(TrialProcedureServices(self.coordinator.function_backend).definitions())
            generator_services = {
                "start_generator": (_object({"participant": {"type": "string"}}), identity),
                "select_candidate": (_object({"participant": {"type": "string"}, "candidate": identity,
                    "evidence": {"type": "array", "items": identity, "uniqueItems": True}}), identity),
            }
            definitions.update({name: ProcedureService(params_schema=params, result_schema=result,
                handler=getattr(self, name), revision="pr08-interaction-v1",
                binding={"environment_version": self.coordinator.environment_version})
                for name, (params, result) in generator_services.items()})
        return definitions

    def start_generator(self, store, journal_id, params):
        from ._generator_execution import GeneratorStartRejected, GeneratorStartUnavailable

        self._check(store, journal_id, params, "start_generator")
        try:
            return _ok(self.generators.start_generator(journal_id, params))
        except GeneratorStartRejected as failure:
            return error_result("rejected", "generator_start_rejected", str(failure))
        except GeneratorStartUnavailable as failure:
            return error_result("unsupported", "generator_start_unavailable", str(failure))

    def select_candidate(self, store, journal_id, params):
        from ._evaluation_candidate_selection import select_candidate

        self._check(store, journal_id, params, "select_candidate")
        try:
            return _ok(select_candidate(store, journal_id)["selection_id"])
        except ValueError as rejection:
            return error_result("rejected", "candidate_selection_rejected", str(rejection))

    def _connection(self, connection_id):
        connection = read_connection(self.store, connection_id)
        if (connection["evaluation_run_id"] != self.run_id
                or connection["environment_version"] != self.coordinator.environment_version):
            raise ValueError("Connection is outside this Evaluation's selected Environment.")
        return connection

    def open_system(self, store, journal_id, params):
        """Reject an attached stream before opening a native peer to a clock owner."""
        self._check(store, journal_id, params, "open_system")
        config = self.coordinator.environment["config"]
        if self.coordinator.environment["mode"] == "connect" and isinstance(config, dict):
            system_id = config.get("system_id")
            with database(store) as db:
                original = db.execute("SELECT 1 FROM evaluation_requests WHERE parent_journal_id=? AND step_key='open'",
                                      (journal_id,)).fetchone()
                active = db.execute("""SELECT m.* FROM evaluation_measurements m
                    JOIN evaluation_connections c USING(connection_id) WHERE c.system_id=?
                    AND m.status IN ('preparing','running','closing') ORDER BY m.rowid""",
                    (system_id,)).fetchall()
                from ._evaluation_measurements import _task

                if not original and any(_system_stop(_task(db, measurement)[1]) is not None for measurement in active):
                    return error_result("unsupported", "system_clock_stop_owner",
                        "A system-clock Stop owns this system through its original connection.")
        return super().open_system(store, journal_id, params)

    def start_candidate(self, store, journal_id, params):
        self._check(store, journal_id, params, "start_candidate")
        try:
            candidate = self.coordinator.candidates.start_candidate(journal_id, params)
        except BudgetAdmissionRejected as failure:
            return error_result("rejected", "budget_exhausted", str(failure))
        except CandidateStartUnavailable as failure:
            if self.generators is None:
                raise
            return error_result("unsupported", "candidate_start_unavailable", str(failure))
        return _ok(candidate["id"])

    def measure(self, store, journal_id, params):
        self._check(store, journal_id, params, "measure")
        background = self.coordinator.candidates.background_resolutions(journal_id, params["request"]["instance"])
        try:
            measurement = admit_measurement(store, service_journal_id=journal_id,
                coordinator_id=self.coordinator.coordinator_id, reply_when_admitted=False, background_resolutions=background)
        except MeasurementSubmissionConflict as conflict:
            return conflict.result
        except MeasurementRejected as rejection:
            return error_result("rejected", "measurement_rejected", str(rejection))
        return _ok(measurement["measurement_id"])

    def list_requests(self, store, journal_id, params):
        self._check(store, journal_id, params, "list_requests")
        self._connection(params["connection_id"])
        self.coordinator.poll(params["connection_id"])
        return _ok(list_system_requests(store, params["connection_id"], evaluation_run_id=self.run_id))

    def assign_request(self, store, journal_id, params):
        self._check(store, journal_id, params, "assign_request")
        connection = self._connection(params["connection_id"])
        try:
            result = assign_system_request(store, connection["system_id"], params["request_id"],
                params["expected_revision"], params["target"], coordinator_id=self.coordinator.coordinator_id, journal_id=journal_id)
        except UnsupportedTransfer:
            return {"outcome": "unsupported", "error": {"code": "control_revocation_required",
                "message": "The old control assignment must confirm revocation before request transfer.", "details": None}}
        return _ok(result)

    def advance_system(self, store, journal_id, params):
        self._check(store, journal_id, params, "advance_system")
        connection = self._connection(params["connection_id"])
        if connection["session"]["clock_mode"] != "external":
            return error_result("unsupported", "clock_mode", "This system does not support external advance.")
        try:
            validate_params("advance", params)
        except ValueError as error:
            return error_result("rejected", "advance_bounds", str(error))
        exact = "to_system_time" in params["until"]
        if exact and "exact_system_clock" not in connection["adapter_description"]["extensions"]:
            return error_result("unsupported", "exact_system_clock", "The provider does not support exact system-clock bounds.")
        if exact:
            if self.coordinator.environment["mode"] != "create":
                return error_result("unsupported", "exact_system_clock", "Exact system-clock advance requires a created system.")
            return self._advance_exact(store, journal_id, params, connection)

        with database(store) as db:
            original = db.execute("""SELECT journal_id FROM evaluation_requests
                WHERE parent_journal_id=? AND step_key='advance'""", (journal_id,)).fetchone()
            other = self._other_advance(db, connection, journal_id)
            plan = None if original or other else _system_advance_plan(db, connection, params, time.time())
        if other:
            return _pending("An earlier system advance is still being reconciled.")
        if original:
            request = lookup_request(store, original["journal_id"])
        else:
            adapter_params = params
            if plan is not None:
                outcome, value = plan
                if outcome == "pending":
                    return _pending(value)
                if outcome != "ok":
                    return error_result(outcome, "system_clock_stop", value)
                adapter_params = value
            request = self.coordinator.adapter_request("advance", adapter_params, parent=journal_id, step="advance",
                                                       connection=connection["connection_id"])
        result = self.coordinator.reconcile_advance(request["journal_id"])
        return result["terminal"] or result["unconfirmed"] or _pending("Original system advance is still being confirmed.")

    @staticmethod
    def _other_advance(db, connection, journal_id):
        return db.execute(f"""SELECT journal_id FROM evaluation_requests
            WHERE connection_id IN (SELECT connection_id FROM evaluation_connections WHERE system_id=?)
            AND {UNSETTLED_ADAPTER_ADVANCE_SQL}
            AND parent_journal_id IS NOT ? LIMIT 1""",
            (connection["system_id"], journal_id)).fetchone()

    def _advance_exact(self, store, journal_id, params, connection):
        # One stable child per clock checkpoint. The parent retains both the
        # original Stop owners and its final result across gateway restarts.
        service = lookup_request(store, journal_id)
        if service["terminal"] is not None:
            return service["terminal"]
        progress = service["progress"].get("exact_advance")
        if progress is None:
            from ._evaluation_measurements import _task

            with database(store) as db:
                owners = [row["measurement_id"] for row in db.execute("""SELECT * FROM evaluation_measurements
                    WHERE connection_id=? AND status IN ('preparing','running','closing') ORDER BY rowid""",
                    (connection["connection_id"],)) if _system_stop(_task(db, row)[1]) is not None]
            progress = {"measurement_ids": owners, "next_step": 0,
                        "system_time": params["until"]["from_system_time"], "boundary": None}
            self._save_exact_progress(journal_id, progress)
        if progress.get("completed"):
            return _ok(progress["boundary"])
        index, current, last = progress["next_step"], progress["system_time"], progress["boundary"]
        target, owners = params["until"]["to_system_time"], progress["measurement_ids"]

        def complete(boundary):
            self._save_exact_progress(journal_id, {**progress, "next_step": index,
                "system_time": boundary["system_time"], "boundary": boundary, "completed": True})
            return _ok(boundary)

        for _ in range(16):
            step = f"advance:{index}"
            with database(store) as db:
                original = db.execute("""SELECT journal_id FROM evaluation_requests
                    WHERE parent_journal_id=? AND step_key=?""", (journal_id, step)).fetchone()
                other = self._other_advance(db, connection, journal_id)
            if other:
                return _pending("An earlier system advance is still being reconciled.")
            if original is None:
                if last is not None and self._exact_owner_closed(owners):
                    return complete(last)
                # Tick dispatch is driven by the runner before admission; only
                # the original confirmed checkpoint is settled below.
                subparams = {"connection_id": connection["connection_id"], "until": {
                    "from_system_time": current, "to_system_time": target}}
                with database(store) as db:
                    plan = _system_advance_plan(db, connection, subparams, time.time())
                if plan is not None:
                    outcome, value = plan
                    if outcome == "pending":
                        return _pending(value)
                    if outcome != "ok":
                        return error_result(outcome, "system_clock_stop", value)
                    subparams = value
                request = self.coordinator.adapter_request("advance", subparams, parent=journal_id, step=step,
                                                           connection=connection["connection_id"])
            else:
                request = lookup_request(store, original["journal_id"])
            result = self.coordinator.reconcile_advance(request["journal_id"])
            terminal = result["terminal"]
            if terminal is None:
                return result["unconfirmed"] or _pending("Original exact advance is still being confirmed.")
            if terminal["outcome"] != "ok":
                return terminal
            last, request = terminal["value"], lookup_request(store, request["journal_id"])
            current = last["system_time"]
            if not self.coordinator.settle_system_clock_stops(owners, last):
                return _pending("The exact checkpoint's system-clock Stop computation is still pending.")
            if (current >= target or current < request["params"]["until"]["to_system_time"]
                    or _advance_emitted_request(store, request) or self._exact_owner_closed(owners)):
                return complete(last)
            index += 1
            progress = {**progress, "next_step": index, "system_time": current, "boundary": last}
            self._save_exact_progress(journal_id, progress)
        return _pending("Exact advance checkpoints are still being processed.")

    def _save_exact_progress(self, journal_id, progress):
        service = lookup_request(self.store, journal_id)
        save_request_progress(self.store, journal_id, {**service["progress"], "exact_advance": progress})

    def _exact_owner_closed(self, owners):
        with database(self.store) as db:
            return any(db.execute("SELECT status FROM evaluation_measurements WHERE measurement_id=?",
                                 (identity,)).fetchone()[0] not in ("preparing", "running") for identity in owners)

    def close_system(self, store, journal_id, params):
        self._check(store, journal_id, params, "close_system")
        self._connection(params["connection_id"])
        if not self.coordinator.refresh_advances():
            return _pending("An admitted system advance must be reconciled before closure.")
        if not self.coordinator.refresh_candidate_services():
            return _pending("An admitted Candidate service must be reconciled before closure.")
        return super().close_system(store, journal_id, params)

    def tick(self):
        # Measure returns its durable identity before context/control startup.
        # Keep channels pumping between iterations, even while functions run.
        if self.generators is not None:
            self.generators.tick()
        self.coordinator.refresh_advances()
        with database(self.store) as db:
            measurements = [row[0] for row in db.execute("""SELECT measurement_id FROM evaluation_measurements
                WHERE evaluation_run_id=? ORDER BY rowid""", (self.run_id,))]
            candidates = [row[0] for row in db.execute("""SELECT id FROM evaluation_candidate_runs WHERE evaluation_run_id=?
                AND close_requested_at IS NOT NULL AND closed_at IS NULL ORDER BY rowid""", (self.run_id,))]
        self.coordinator.tick_measurements_and_channels(measurements)
        for identity in candidates:
            candidate = read_candidate_run(self.store, identity)
            for actor in candidate["bindings"].values():
                from .evaluation_ledger import read_actor

                if not read_actor(self.store, actor)["managed"]:
                    self.coordinator.candidates.observe(actor, cancel=True)
            try:
                finish_candidate_close(self.store, identity)
            except ValueError:
                continue


def _advance_emitted_request(store, advance):
    receipt = advance["progress"].get("system_advance")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("boundary"), dict):
        return False
    poll = lookup_request(store, receipt["poll_journal_id"])
    return any(message["payload"]["type"] == "operation_requested"
               for message in poll["terminal"]["value"]["messages"])
