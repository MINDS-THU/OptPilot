"""Internal developer runner for the first end-to-end batch Evaluation slice.

This is intentionally not a CLI launch API. Callers supply concrete local
providers; startup freezes their identities, and step() advances durable facts.
The procedure host is trusted; Candidate values and isolated FunctionRefs have
their distinct execution paths. No platform/limit capability is inferred.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from ._batch_execution import BatchExecutionBroker
from ._batch_measurements import BatchMeasurementCoordinator
from ._batch_services import BatchProcedureServices
from ._batch_support import batch_budget_meters, require_batch_support
from ._evaluation_calls import reject_unsubmitted_call
from ._evaluation_executions import prepare_execution, read_execution, update_execution
from ._evaluation_lifecycle import _runner_close_blockers, begin_candidate_close, record_evaluation_activity_end, seal_evaluation
from ._evaluation_measurements import request_measurement_close
from ._evaluation_records import close_connection
from ._evaluation_results import finish_report, read_report
from ._evaluation_store import fixed_definition, text
from ._experiment_store import database, encode
from .batch_adapter_runtime import BatchAdapterHost, resolve_batch_host
from .evaluation_ledger import admit_evaluation, allocate_evaluation, read_evaluation, record_actor_state
from .procedure_services import ProcedureServiceGateway, procedure_service_resolution
from .function_runtime import reconcile_function_budgets, run_computation


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}


def cleanup_request_id(run_id, connection_id):
    return "batch:cleanup:" + run_id + ":" + connection_id


def request_connection_cleanup(coordinator, run_id, connection_id, action):
    """Both controller and recovery must address the same executor-owned intent."""
    request = coordinator.adapter_request("close", {"connection_id": connection_id, "action": action},
        identity=cleanup_request_id(run_id, connection_id), connection=connection_id)
    return coordinator.dispatch(request["journal_id"])


def settle_if_ready(store, run_id, *, adapter_id=None, finish_adapter=None):
    """Reaudit after the last owned provider closes, including on controller loss."""
    blockers = _runner_close_blockers(store, run_id)
    if finish_adapter is not None:
        path = "executions/" + text(adapter_id, "adapter execution")
        if all(item["path"] == path for item in blockers):
            if not finish_adapter():
                return blockers or [{"path": path, "message": "Adapter termination is unconfirmed."}]
            blockers = _runner_close_blockers(store, run_id)
    if not blockers:
        record_evaluation_activity_end(store, run_id)
        seal_evaluation(store, run_id)
    return blockers


class BatchEvaluationRunner:
    _batch_broker = None
    _tool_broker = None
    _function_budgets = False

    def __init__(self, store, evaluation, runtime, *, state_dir, simulation_backend, procedure_backend,
                 function_backend, initialization_schema, environment=None, run_id=None, tool_backends=None,
                 guarded_adapter=None):
        simulation_description = simulation_backend.describe()
        procedure_description = procedure_backend.describe()
        function_description = function_backend.describe()
        budget_meters = batch_budget_meters(store, evaluation, runtime, simulation_backend, simulation_description,
            procedure_description=procedure_description, function_backend=function_backend,
            function_description=function_description, environment=environment, tool_backends=tool_backends)
        require_batch_support(store, evaluation, runtime, environment=environment, budget_meters=budget_meters)
        from ._tool_services import check_tool_recovery, resolve_tool_backends, ToolProcedureService

        tool_resolution = resolve_tool_backends(store, evaluation, runtime, tool_backends)
        self.store, self.procedure_backend, self.function_backend = store, procedure_backend, function_backend
        self.state_dir = Path(state_dir).expanduser().absolute()
        with database(store) as db:
            self.evaluation = fixed_definition(db, evaluation, "Evaluation")["spec"]
            name = environment if environment is not None else next(iter(self.evaluation["environments"]))
            self.environment_version = self.evaluation["environments"][name]
            selected = fixed_definition(db, self.environment_version, "Environment")["spec"]
        # Check the declared simulation Backend before creating any provider
        # subprocess. The broker repeats this check on every original call.
        config = selected["config"]
        if not isinstance(config, dict) or config.get("backend") not in selected["backends"]:
            raise ValueError("Selected Environment has no batch simulation Backend configuration.")
        if encode(selected["backends"][config["backend"]]) != encode(simulation_backend.binding(store)):
            raise ValueError("Supplied simulation Backend differs from the fixed Environment binding.")
        run = allocate_evaluation(store, evaluation, runtime, run_id=run_id)
        self.run_id = run["id"]
        check_tool_recovery(run, tool_resolution)
        if tool_resolution is not None:
            from ._tool_execution import ToolExecutionBroker

            self._tool_broker = ToolExecutionBroker(store, self.run_id, tool_backends, tool_resolution)
        coordinator_id = "coordinator:" + self.run_id
        old = run["resolution"].get("batch") if run["admitted_at"] is not None else None
        deployment = {"run_id": self.run_id, "environment_version": self.environment_version}
        if guarded_adapter is not None:
            from ._guarded_batch_adapter import GuardedAdapterDeployment

            if (type(guarded_adapter) is not GuardedAdapterDeployment or
                    guarded_adapter.backend.backend_id in {simulation_description["backend_id"],
                        procedure_description["backend_id"], function_description["backend_id"]}):
                raise ValueError("An isolated Adapter requires its own dedicated deployment.")
            host_resolution = guarded_adapter.resolve(store, self.environment_version, deployment, initialization_schema)
        else:
            host_resolution = old["host"] if old else resolve_batch_host(store, self.environment_version,
                deployment=deployment, initialization_schema=initialization_schema)
        provenance = {"state_dir": str(self.state_dir), "coordinator_id": coordinator_id, "host": host_resolution,
                      "procedure_backend": procedure_backend.binding(store), "procedure_description": procedure_description,
                      "function_backend": function_backend.binding(store), "function_description": function_description}
        budgeted = any(limit["meter"] in budget_meters for limit in self.evaluation["budget"]["limits"])
        self._function_budgets = any(limit["meter"] in budget_meters and limit["meter"] in function_description["meters"]
                                     for limit in self.evaluation["budget"]["limits"])
        if budgeted:
            provenance["simulation_description"] = simulation_description
        if old is not None and encode(old) != encode(provenance):
            raise ValueError("Recovery providers or state directory differ from this Evaluation's fixed startup.")
        def attach_broker(provider_id, deployment):
            self._batch_broker = BatchExecutionBroker(store, environment_version=self.environment_version,
                provider_id=provider_id, deployment=deployment, coordinator_id=coordinator_id, backend=simulation_backend,
                budget_description=simulation_description if budgeted else None)
            return self._batch_broker

        def contracts(handlers):
            services = handlers.definitions()
            if self._tool_broker is not None:
                services["use_tool"] = ToolProcedureService(self._tool_broker, tool_resolution).definition()
            service_resolution = procedure_service_resolution(store, services, evaluation_version=evaluation,
                                                              permission_backend=function_backend)
            resolution = {"batch": provenance, "procedure_services": service_resolution}
            if tool_resolution is not None:
                resolution["tools"] = tool_resolution
            return services, resolution

        if guarded_adapter is not None:
            # Freeze declarations against the run's store and Environment
            # before any provider code starts. No handler is dispatched here.
            # After activation, admission checks the actual handlers again.
            _, declared = contracts(BatchProcedureServices(self))
            admit_evaluation(store, self.run_id, resolution=declared)
            self.host = guarded_adapter.activate(store, self.run_id, state_dir=self.state_dir / "adapter",
                                                 broker_factory=attach_broker)
        else:
            self.host = BatchAdapterHost(store, self.environment_version, state_dir=self.state_dir / "adapter",
                deployment=deployment, coordinator_id=coordinator_id, resolution=host_resolution,
                initialization_schema=initialization_schema, broker_factory=attach_broker)
        try:
            self.transport = self.host.attach()
            self.coordinator = BatchMeasurementCoordinator(store, self.run_id, environment_version=self.environment_version,
                coordinator_id=coordinator_id, host=self.host, transport=self.transport, function_backend=function_backend)
            self.handlers = BatchProcedureServices(self.coordinator)
            services, resolution = contracts(self.handlers)
            run = admit_evaluation(store, self.run_id, resolution=resolution)
            self.procedure_id = run["procedure_run_id"]
            self.gateway = ProcedureServiceGateway(store, self.run_id, services, permission_backend=function_backend)
            self.procedure_submission = "procedure:" + self.procedure_id
            self._procedure_input = {"program": self.evaluation["procedure"], "start": {
                "type": "program_started", "program_run_id": self.procedure_id, "role": "procedure",
                "options": self.evaluation["procedure_options"], "evaluation": self.evaluation},
                "services": {name: {"params_schema": service.params_schema, "result_schema": service.result_schema}
                             for name, service in services.items()}}
            self._provenance = provenance
            self._ensure_procedure()
        except BaseException:
            self.host.close()
            raise

    def _settlement_lock(self):
        from ._docker_execution_procedure_host import GuardedProcedureHost
        if type(self.procedure_backend) is GuardedProcedureHost:
            return self.procedure_backend.store.lock(self.procedure_submission, kind="settlement")
        return nullcontext()

    def _ensure_procedure(self):
        with self._settlement_lock():
            return self._attach_procedure()

    def _attach_procedure(self):
        from ._docker_execution_procedure_host import GuardedProcedureHost
        from ._evaluation_wall_time import applied_wall_time_limits

        guarded = type(self.procedure_backend) is GuardedProcedureHost
        native = self.procedure_backend.native_input(self._procedure_input) if guarded else self._procedure_input
        limits = applied_wall_time_limits(self.store, self.run_id) if guarded else []
        with database(self.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                (self._provenance["procedure_description"]["backend_id"], self.procedure_submission)).fetchone()
        if row:
            execution = read_execution(self.store, row[0])
            if (encode(execution["input"]) != encode(native)
                    or encode(execution["backend_binding"]) != encode(self._provenance["procedure_backend"])
                    or {"kind": "program_run", "id": self.procedure_id} not in execution["links"]):
                raise ValueError("Original procedure execution differs from the admitted program.")
            if guarded:
                self.procedure_backend.verify(execution["request"], native, limits)
        else:
            prepared = self.procedure_backend.prepare(native, limits)
            if not prepared["ready"]:
                raise ValueError("Procedure runtime is unavailable: " + encode(prepared["issues"]))
            if guarded:
                self.procedure_backend.verify(prepared["request"], native, limits)
            execution = prepare_execution(self.store, submission_id=self.procedure_submission,
                backend_binding=self._provenance["procedure_backend"], backend_description=self._provenance["procedure_description"],
                input=native, prepared=prepared,
                links=[{"kind": "evaluation_run", "id": self.run_id}, {"kind": "program_run", "id": self.procedure_id}])
        self.procedure_execution_id = execution["execution_id"]
        if guarded and read_evaluation(self.store, self.run_id)["sealed_at"] is not None:
            return execution
        if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
            submit = self.procedure_backend.stage if guarded else self.procedure_backend.submit
            state = submit(self.procedure_submission, execution["request"])
            if state["uncertainty"] and state["status"] != execution["state"]["status"]:
                state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
            execution = update_execution(self.store, self.procedure_execution_id, state=state)
        return self._observe_procedure(execution)

    def _observe_procedure(self, execution=None):
        from ._docker_execution_procedure_host import GuardedProcedureHost

        execution = execution or read_execution(self.store, self.procedure_execution_id)
        if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
            options = {}
            if type(self.procedure_backend) is GuardedProcedureHost:
                def before_release(confirmed):
                    # An initially uncertain submission can first acquire its
                    # native identity on a later inspect, including on recovery.
                    nonlocal execution
                    from ._guarded_settlement import arm_settlement

                    if execution["state"] != confirmed:
                        execution = update_execution(self.store, self.procedure_execution_id, state=confirmed)
                    arm_settlement(self.store, self.run_id, self.procedure_backend, execution,
                                   worker=getattr(self._batch_broker, "backend", None),
                                   adapter=self.host if callable(getattr(self.host, "finish_guarded", None)) else None)

                options["before_release"] = before_release
            state = self.procedure_backend.inspect(self.procedure_submission, execution["backend_execution_id"], **options)
            if state["uncertainty"] and state["status"] != execution["state"]["status"]:
                state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
            if not options or execution["state"] != state:
                execution = update_execution(self.store, self.procedure_execution_id, state=state)
        if execution["backend_execution_id"] is not None:
            execution = update_execution(self.store, self.procedure_execution_id,
                                         result=self.procedure_backend.results(execution["backend_execution_id"]))
        elif (execution["state"]["status"] == "rejected" and not execution["state"]["uncertainty"]
              and callable(getattr(self.procedure_backend, "submission_result", None))):
            execution = update_execution(self.store, self.procedure_execution_id,
                                         result=self.procedure_backend.submission_result(self.procedure_submission))
        record_actor_state(self.store, self.procedure_id, {"status": execution["state"]["status"],
            "uncertainty": execution["state"]["uncertainty"], "execution_ids": [self.procedure_execution_id], "candidates": None})
        return execution

    def _reports(self):
        with database(self.store) as db:
            revisions = [row[0] for row in db.execute("""SELECT revision FROM evaluation_reports
                WHERE evaluation_run_id=? AND result_json IS NULL ORDER BY revision""", (self.run_id,))]
        for revision in revisions:
            report = read_report(self.store, self.run_id, revision=revision)
            computation = self.coordinator.function(cause=f"report:{self.run_id}:{revision}:aggregate", purpose="aggregate",
                owner=self.coordinator.evaluation_version, pointer="/spec/report/aggregate", input_factory=lambda: report["rows"])
            if computation["finished_at"] is None:
                continue
            result = {"rows": report["rows"]}
            if computation["error"] is None:
                result["aggregate"] = computation["output"]
            else:
                error = computation["error"]
                message = error if isinstance(error, str) else error.get("message") if isinstance(error, dict) else None
                result["error"] = message if isinstance(message, str) else encode(error)
            finish_report(self.store, self.run_id, revision, result, computation_id=computation["computation_id"])

    def step(self):
        """Advance bounded original work; return facts, never inferred success.

        While an actor remains active, blockers may be a known nonempty subset.
        An empty list requires the full closure audit; lifecycle writes recheck it.
        """
        with self._settlement_lock():
            return self._step_locked()

    def _step_locked(self):
        run = read_evaluation(self.store, self.run_id)
        if run["sealed_at"] is not None:
            return {"run": run, "blockers": [], "report": read_report(self.store, self.run_id)}
        execution = self._observe_procedure()
        if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]:
            self._cleanup(execution["state"]["status"])
        # The gateway can finish an already-dispatched original service after
        # procedure exit, while rejecting any fresh handler work at that point.
        self.gateway.pump(self.procedure_backend, self.procedure_submission)
        self.handlers.tick()
        execution = self._observe_procedure()
        if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]:
            self._cleanup(execution["state"]["status"])
        self._reports()
        if self._batch_broker is not None:
            self._batch_broker.reconcile_budget(self.run_id)
        if self._tool_broker is not None:
            self._tool_broker.tick()
        if self._function_budgets:
            reconcile_function_budgets(self.store, self.run_id, self.function_backend)
        host = getattr(self, "host", None)
        blockers = settle_if_ready(self.store, self.run_id, adapter_id=getattr(host, "execution_id", None),
                                   finish_adapter=getattr(host, "finish_guarded", None))
        return {"run": read_evaluation(self.store, self.run_id), "blockers": blockers,
                "report": read_report(self.store, self.run_id)}

    def _connection_cleanup_ready(self):
        return True

    def _connection_close_action(self, connection):
        return "terminate"

    def _cleanup(self, program_status):
        """Executor cleanup after an actual procedure exit, without fake services."""
        with database(self.store) as db:
            measurements = [row[0] for row in db.execute("""SELECT measurement_id FROM evaluation_measurements
                WHERE evaluation_run_id=? AND status IN ('preparing','running','closing')""", (self.run_id,))]
            candidates = [row[0] for row in db.execute("SELECT id FROM evaluation_candidate_runs WHERE evaluation_run_id=? AND closed_at IS NULL", (self.run_id,))]
            computations = [row[0] for row in db.execute("SELECT computation_id FROM evaluation_computations WHERE evaluation_run_id=? AND finished_at IS NULL",
                                                         (self.run_id,))]
        for identity in computations:
            run_computation(self.store, identity, backend=self.function_backend)
        for identity in measurements:
            request_measurement_close(self.store, identity, "cancelled" if program_status == "cancelled" else "failed",
                                      coordinator_id=self.coordinator.coordinator_id)
        for identity in candidates:
            begin_candidate_close(self.store, identity)
        with database(self.store) as db:
            calls = [row[0] for row in db.execute("""SELECT c.call_id FROM evaluation_calls c
                JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id WHERE m.evaluation_run_id=?""", (self.run_id,))]
        for identity in calls:
            reject_unsubmitted_call(self.store, identity, coordinator_id=self.coordinator.coordinator_id)
        self.handlers.tick()
        if self._tool_broker is not None:
            self._tool_broker.tick()
        if not self._connection_cleanup_ready():
            return
        with database(self.store) as db:
            connections = [dict(row) for row in db.execute("SELECT * FROM evaluation_connections WHERE evaluation_run_id=?",
                                                           (self.run_id,))]
        for connection in connections:
            action = self._connection_close_action(connection)
            if connection["termination_confirmed_at"] is not None or (
                    action == "disconnect" and connection["disconnected_at"] is not None):
                self.coordinator.refresh_calls(connection["connection_id"], poll_after=False)
                continue
            self.coordinator.refresh_calls(connection["connection_id"], poll_after=connection["disconnected_at"] is None)
            if action is None:
                continue
            reply = request_connection_cleanup(self.coordinator, self.run_id, connection["connection_id"], action)
            if reply["terminal"] is not None and reply["terminal"]["outcome"] == "ok":
                if connection["disconnected_at"] is None:
                    self.coordinator.poll(connection["connection_id"])
                close_connection(self.store, close_journal_id=reply["journal_id"], coordinator_id=self.coordinator.coordinator_id)

    def close(self):
        """Release the controller/provider transport; native work keeps its IDs."""
        self.host.close()
