"""Internal bounded PR06 Evaluation runner with actual isolated Candidate programs.

The external-clock simulation is its declared trusted Adapter process. Candidate
channels and pure functions run through their separately fixed Docker providers;
the trusted procedure host retains its original process across controller loss.
This developer runner does not advertise the remaining full M3 capabilities.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import sys

from ._batch_runner import BatchEvaluationRunner
from ._batch_support import require_interaction_support
from ._candidate_execution import CandidateExecutionManager
from .candidate_runtime import CandidateDockerBackend, _candidate_backend_binding_matches
from ._candidate_services import CandidateServiceGateway, candidate_service_resolution
from ._evaluation_store import fixed_definition
from ._evaluation_trial_completion import settle_abandoned_trials
from ._evaluation_trials import trial_service_resolution
from ._experiment_store import database, encode, read_database
from ._generator_execution import GeneratorExecutionManager
from ._generator_services import GeneratorTrialGateway
from ._interaction_coordinator import InteractionCoordinator
from ._interaction_services import InteractionProcedureServices
from .callback_adapter_runtime import CallbackAdapterHost, resolve_callback_host
from .evaluation_ledger import admit_evaluation, allocate_evaluation
from .procedure_services import ProcedureServiceGateway, procedure_service_resolution
from ._docker_execution_contract import EXECUTION_COUNT_METER


def _function_budget_meters(store, evaluation, function_backend, candidate_backend, procedure_backend, *,
                            generator_backend, background_backend, tool_backends, environment):
    """Admit only meters fully covered by every active provider that consumes them."""
    if any(provider is not None for provider in (generator_backend, background_backend, tool_backends)):
        return {}
    if not callable(getattr(function_backend, "budget_usage", None)):
        return {}
    description = function_backend.describe()
    with read_database(store) as db:
        document = fixed_definition(db, evaluation, "Evaluation")["spec"]
        if not document["budget"]["limits"]:
            return {}
        name = environment if environment is not None else next(iter(document["environments"]), None)
        if name not in document["environments"] or fixed_definition(db, document["environments"][name], "Environment")["spec"]["backends"]:
            return {}
        programs = any(binding["kind"] == "program" for ref in document["participants"].values()
            for definition in [fixed_definition(db, ref, ("Candidate", "CandidateGenerator"))]
            if definition["kind"] == "Candidate"
            for implementation in definition["spec"]["implementations"] for binding in implementation["bindings"].values())
    procedure_meters = set(procedure_backend.describe()["meters"])
    uncovered = set(procedure_meters)
    candidate_modes = None
    if programs:
        if candidate_backend is None:
            return {}
        candidate_meters = candidate_backend.describe()["meters"]
        uncovered.update(candidate_meters)
        uncovered.add(EXECUTION_COUNT_METER)
        count = candidate_meters.get(EXECUTION_COUNT_METER)
        if (EXECUTION_COUNT_METER not in procedure_meters and isinstance(candidate_backend, CandidateDockerBackend)
                and count is not None and count["unit"] == "executions" and callable(getattr(candidate_backend, "budget_usage", None))):
            candidate_modes = set(count["enforcement"])
    meters = {name: meter for name, meter in description["meters"].items() if meter["enforcement"] and name not in uncovered}
    count = description["meters"].get(EXECUTION_COUNT_METER)
    if candidate_modes is not None and count is not None and count["unit"] == "executions":
        modes = [mode for mode in count["enforcement"] if mode in candidate_modes]
        if modes:
            meters[EXECUTION_COUNT_METER] = {**count, "enforcement": modes}
    return meters


class InteractionEvaluationRunner(BatchEvaluationRunner):
    def _make_coordinator(self, *args, **kwargs):
        return InteractionCoordinator(*args, **kwargs)

    def _make_services(self, coordinator):
        return InteractionProcedureServices(coordinator, generators=self.generators)

    def __init__(self, store, evaluation, runtime, *, state_dir, candidate_backend, procedure_backend,
                 function_backend, initialization_schema, environment=None, run_id=None, background_backend=None,
                 generator_backend=None, shared_host=None, tool_backends=None, approved_host_resolution=None,
                 simcraft_decisions=None, procedure_local_submissions=False):
        if type(procedure_local_submissions) is not bool:
            raise ValueError("procedure_local_submissions must be a boolean.")
        self._owns_host = shared_host is None
        if shared_host is not None and not isinstance(shared_host, CallbackAdapterHost):
            raise ValueError("Connect requires an active trusted CallbackAdapterHost.")
        if shared_host is not None and approved_host_resolution is not None:
            raise ValueError("A shared Callback host cannot be replaced by a local reviewed deployment.")
        budget_meters = _function_budget_meters(store, evaluation, function_backend, candidate_backend, procedure_backend,
            generator_backend=generator_backend, background_backend=background_backend, tool_backends=tool_backends, environment=environment)
        require_interaction_support(store, evaluation, runtime, environment=environment,
                                    background_provider=background_backend is not None,
                                    generator_provider=generator_backend is not None, shared_callback=shared_host is not None,
                                    budget_meters=budget_meters)
        from ._tool_services import check_tool_recovery, resolve_tool_backends, ToolProcedureService

        tool_resolution = resolve_tool_backends(store, evaluation, runtime, tool_backends)
        self.store, self.procedure_backend, self.function_backend = store, procedure_backend, function_backend
        self.state_dir = Path(state_dir).expanduser().absolute()
        with database(store) as db:
            self.evaluation = fixed_definition(db, evaluation, "Evaluation")["spec"]
            name = environment if environment is not None else next(iter(self.evaluation["environments"]))
            self.environment_version = self.evaluation["environments"][name]
        self._function_budgets = any(limit["meter"] in budget_meters for limit in self.evaluation["budget"]["limits"])
        candidate_binding = None if candidate_backend is None else candidate_backend.binding(store)
        generator_providers = {}
        for participant in self.evaluation["participants"]:
            runtime_selection = runtime["spec"]["participants"].get(participant, {})
            selected = runtime_selection.get("candidate")
            if selected is not None and not _candidate_backend_binding_matches(
                    candidate_binding, runtime["spec"]["backends"][selected]):
                raise ValueError("Candidate provider differs from the fixed participant RuntimeSettings binding.")
            selected = runtime_selection.get("generator")
            if selected is not None and selected not in generator_providers:
                provider = generator_backend.get(selected) if isinstance(generator_backend, Mapping) else generator_backend
                expected = runtime["spec"]["backends"][selected]
                if provider is None or encode(provider.binding(store)) != encode(expected):
                    raise ValueError("Generator provider differs from the fixed participant RuntimeSettings binding.")
                generator_providers[selected] = {"binding": expected, "description": provider.describe()}
        run = allocate_evaluation(store, evaluation, runtime, run_id=run_id)
        self.run_id = run["id"]
        # A new launch defaults to the original global namespace. Recovery
        # always uses the scope fixed by admission, including legacy runs.
        procedure_local_submissions = procedure_local_submissions or simcraft_decisions is not None
        if run["admitted_at"] is not None:
            stored_local = run["resolution"].get("measurement_submission_scope") == "procedure-v1"
            if procedure_local_submissions and not stored_local:
                raise ValueError("Cannot change the measurement submission scope during recovery.")
            procedure_local_submissions = stored_local
        check_tool_recovery(run, tool_resolution)
        if tool_resolution is not None:
            from ._tool_execution import ToolExecutionBroker

            self._tool_broker = ToolExecutionBroker(store, self.run_id, tool_backends, tool_resolution)
        self.candidates = CandidateExecutionManager(store, self.run_id, backend=candidate_backend,
                                                    background_backend=background_backend)
        self.generators = None
        if generator_providers:
            generator_gateway = GeneratorTrialGateway(store, self.run_id, permission_backend=function_backend,
                                                      tool_broker=self._tool_broker)
            self.generators = GeneratorExecutionManager(store, self.run_id, backend=generator_backend,
                                                        handler=generator_gateway.dispatch)
            generator_gateway.artifact_capture = self.generators.save_artifact
            generator_gateway.artifact_stage = self.generators.read_artifact
        coordinator_id = "coordinator:" + self.run_id if shared_host is None else shared_host.coordinator_id
        old = run["resolution"].get("interaction") if run["admitted_at"] is not None else None
        deployment = {"run_id": self.run_id, "environment_version": self.environment_version}
        if simcraft_decisions is not None:
            if (shared_host is not None or approved_host_resolution is not None or candidate_backend is None
                    or not callable(simcraft_decisions) or getattr(simcraft_decisions, "__self__", None) is not candidate_backend
                    or self.evaluation["budget"]["limits"] or len(self.evaluation["participants"]) != 1
                    or len(self.evaluation["instances"]) != 1 or self.evaluation["trials"]):
                raise ValueError("Synchronous SimCraft decisions need a dedicated single-Candidate deployment.")
            deployment["simcraft_decisions"] = "trusted-synchronous-v1"
        if shared_host is None:
            if approved_host_resolution is not None:
                from .sdk.protocol import _validator

                # Validate the approval before even constructing the process
                # host. Its constructor repeats this check against persisted
                # startup state; neither path may replace the reviewed bytes.
                validator = object.__new__(CallbackAdapterHost)
                validator.store, validator.environment_version = store, self.environment_version
                validator.resolution = approved_host_resolution
                validator._validate_resolution(deployment, sys.executable)
                initial = _validator({"type": "null"} if initialization_schema is None else initialization_schema).schema
                if encode(approved_host_resolution["initialization_schema"]) != encode(initial):
                    raise ValueError("Initialization schema differs from the reviewed Callback host resolution.")
                if old is not None and encode(old["host"]) != encode(approved_host_resolution):
                    raise ValueError("Reviewed Callback host differs from this Evaluation's fixed startup.")
                host_resolution = approved_host_resolution
            else:
                host_resolution = old["host"] if old else resolve_callback_host(store, self.environment_version,
                    deployment=deployment, initialization_schema=initialization_schema)
        else:
            host_resolution = shared_host.resolution
        provenance = {"state_dir": str(self.state_dir), "coordinator_id": coordinator_id, "host": host_resolution,
            "procedure_backend": procedure_backend.binding(store), "procedure_description": procedure_backend.describe(),
            "function_backend": function_backend.binding(store), "function_description": function_backend.describe(),
            "candidate_backend": candidate_binding,
            "candidate_description": None if candidate_backend is None else candidate_backend.describe()}
        if background_backend is not None:
            provenance["background_provider"] = self.candidates.background_provider()
        if self.generators is not None:
            provenance["generator_providers"] = generator_providers
        if shared_host is not None:
            provenance["shared_host"] = {"state_dir": str(shared_host.state_dir), "provider_id": shared_host.provider_id}
        if old is not None and encode(old) != encode(provenance):
            same_candidate_alias = (isinstance(old, dict)
                and _candidate_backend_binding_matches(old.get("candidate_backend"), provenance["candidate_backend"])
                and encode({key: value for key, value in old.items() if key != "candidate_backend"})
                    == encode({key: value for key, value in provenance.items() if key != "candidate_backend"}))
            if not same_candidate_alias:
                raise ValueError("Recovery providers or state directory differ from this Evaluation's fixed startup.")
        self.host = shared_host if shared_host is not None else CallbackAdapterHost(
            store, self.environment_version, state_dir=self.state_dir / "adapter", deployment=deployment,
            coordinator_id=coordinator_id, resolution=host_resolution, initialization_schema=initialization_schema,
            **({"simcraft_decisions": simcraft_decisions} if simcraft_decisions is not None else {}))
        try:
            self.transport = (self.host.attach() if shared_host is None else
                              self.host.connect_transport(store, self.environment_version))
            self.coordinator = self._make_coordinator(store, self.run_id, environment_version=self.environment_version,
                coordinator_id=coordinator_id, host=self.host, transport=self.transport, function_backend=function_backend,
                candidates=self.candidates)
            self.handlers = self._make_services(self.coordinator)
            services = self.handlers.definitions()
            if self._tool_broker is not None:
                services["use_tool"] = ToolProcedureService(self._tool_broker, tool_resolution).definition()
            service_resolution = procedure_service_resolution(store, services, evaluation_version=evaluation,
                                                              permission_backend=function_backend)
            candidate_resolution = candidate_service_resolution(store, evaluation_version=evaluation,
                environment_version=self.environment_version, permission_backend=function_backend)
            resolution = {"interaction": provenance, "procedure_services": service_resolution,
                          "candidate_services": candidate_resolution}
            if procedure_local_submissions:
                resolution["measurement_submission_scope"] = "procedure-v1"
            if tool_resolution is not None:
                resolution["tools"] = tool_resolution
            if self.generators is not None:
                resolution["generator_trial_service"] = trial_service_resolution(
                    store, evaluation_version=evaluation, permission_backend=function_backend,
                )
            run = admit_evaluation(store, self.run_id, resolution=resolution)
            self.coordinator.candidate_services = CandidateServiceGateway(store, self.run_id, function_backend,
                coordinator_id=coordinator_id)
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
            self.close()
            raise

    def _reports(self):
        if self._owns_host and getattr(self.host, "state_dir", None) is not None:
            from ._measurement_replays import archive_traces
            archive_traces(self.store, self.run_id, Path(self.host.state_dir) / "provider")
        return super()._reports()

    def _connection_cleanup_ready(self):
        # A provider may have advanced its world before its original response
        # acquired a committed Core receipt. Recover that exact work before
        # physical termination can close the provider's polling connection.
        advances = self.coordinator.refresh_advances()
        services = self.coordinator.refresh_candidate_services()
        return advances and services

    def _cleanup(self, program_status):
        if self.generators is not None:
            self.generators.stop()
        super()._cleanup(program_status)
        if self.generators is not None:
            settle_abandoned_trials(self.store, self.run_id, program_status)

    def _connection_close_action(self, connection):
        if not self._owns_host:
            return "disconnect"
        with database(self.store) as db:
            peers = db.execute("""SELECT 1 FROM evaluation_connections WHERE system_id=? AND connection_id<>?
                                AND disconnected_at IS NULL LIMIT 1""",
                               (connection["system_id"], connection["connection_id"])).fetchone()
        return "terminate" if peers is None else None

    def close(self):
        if self._owns_host:
            super().close()
