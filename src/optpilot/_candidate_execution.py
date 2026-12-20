"""Trusted Core bridge to the isolated persistent program provider.

The service gateway owns authorization to start a Candidate. This bridge fixes
the selected runtime and journals every execution/channel identity before native
effects. It never grants access from the mere presence of historical messages.
"""

from __future__ import annotations

import os

from ._candidate_delivery import authorized_program_input
from ._content_identity import request_digest
from ._docker_execution_contract import EXECUTION_COUNT_METER
from ._evaluation_budget_reservations import (
    BudgetAdmissionRejected, candidate_no_dispatch_proof, find_budget_reservation, reject_budget_preparation,
    settle_execution_budget, stage_budget_submission,
)
from ._evaluation_computations import _escape
from ._evaluation_executions import (
    _prepared, _result, _usage, _value, add_execution_links, prepare_execution, read_execution, record_preparation, update_execution,
)
from ._evaluation_program_messages import (
    _can_deliver_program, append_program_message, read_program_messages, record_program_message,
)
from ._evaluation_measurements import read_measurement
from ._evaluation_requests import lookup_request
from ._evaluation_store import fixed_definition, get_run, json_copy, text
from ._experiment_store import database, encode, read_database
from ._evaluation_usage_allocations import _linked_scope, attribute_usage
from ._execution_use_runtime import observe_execution_use
from .candidate_runtime import (
    CandidateDockerBackend, _canonical_candidate_backend_binding,
    _candidate_backend_binding_matches, freeze_candidate_sdk,
)
from .definition_resources import freeze_file
from .evaluation_ledger import (
    _candidate_definition, admit_candidate, read_actor, read_candidate_run, read_evaluation, record_actor_state,
)


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_FORMAT = "optpilot.candidate.execution.v1"
_BACKGROUND_FORMAT = "optpilot.background.execution.v1"


class CandidateStartUnavailable(ValueError):
    """The requested Candidate cannot start on the configured provider."""


class CandidateExecutionManager:
    """Use the selected Candidate backend and optional trusted background backend.

    The provider owns original process recovery. A Core restart may resubmit its
    fixed identity, never allocate a replacement. Explicit grants are currently
    the declared ProgramRef source and frozen SDK; business JSON is not scanned
    for resource-shaped objects or converted into implicit host access.
    """

    def __init__(self, store, evaluation_run_id, *, backend, background_backend=None):
        self.store, self.backend = store, backend
        self.background_backend = background_backend
        self.run_id = text(evaluation_run_id, "evaluation_run_id")
        read_evaluation(store, self.run_id)
        self.implementation = freeze_file(store, __file__)
        self._combined_reads = os.environ.get("OPTPILOT_CANDIDATE_COMBINED_READS") == "1"

    def _backend(self, resolution, role):
        backend = self.background_backend if role == "background" else self.backend
        if backend is None:
            raise ValueError(f"The original {role} backend is unavailable.")
        live_binding = backend.binding(self.store)
        binding_matches = (_candidate_backend_binding_matches(live_binding, resolution["backend_binding"])
            if isinstance(backend, CandidateDockerBackend) else encode(live_binding) == encode(resolution["backend_binding"]))
        if (not binding_matches
            or encode(backend.describe()) != encode(resolution["backend_description"])):
            raise ValueError(f"{role.capitalize()} backend differs from its frozen admission resolution.")
        return backend

    def background_provider(self):
        """Return the trusted deployment binding for Evaluation admission."""
        backend = self.background_backend
        if backend is None:
            return None
        return json_copy({"backend_binding": backend.binding(self.store), "backend_description": backend.describe()})

    def _measure_journal(self, journal_id, run):
        journal = lookup_request(self.store, journal_id)
        params = journal["params"]
        if (journal["evaluation_run_id"] != self.run_id or journal["channel"] != "service"
                or journal["method"] != "measure" or journal["actor_run_id"] != run["procedure_run_id"]
                or not isinstance(params, dict) or set(params) != {"request"}
                or not isinstance(params["request"], dict)):
            raise ValueError("Background startup requires its original admitted procedure measure request.")
        return journal

    def background_resolutions(self, service_journal_id, task_instance_version):
        """Freeze readiness and runtime identity for the pending measurement's programs."""
        run = read_evaluation(self.store, self.run_id)
        journal = self._measure_journal(service_journal_id, run)
        request = journal["params"]["request"]
        if request.get("instance") != task_instance_version:
            raise ValueError("Background startup TaskInstance differs from the original measure request.")
        with database(self.store) as db:
            instance = fixed_definition(db, task_instance_version, "TaskInstance")["spec"]
            from ._evaluation_measurements import measurement_submission_key
            storage_id = measurement_submission_key(run["resolution"], run["procedure_run_id"],
                                                    request.get("submission_id"))
            original = db.execute("SELECT 1 FROM evaluation_measurements WHERE submission_id=?",
                                  (storage_id,)).fetchone()
        programs = instance["background"]["programs"]
        if not programs or original is not None:
            # The measurement ledger validates the exact submission and owns
            # replay, including when a provider no longer passes readiness.
            return {}
        fixed = run["resolution"].get("interaction", {}).get("background_provider")
        if not isinstance(fixed, dict) or set(fixed) != {"backend_binding", "backend_description"}:
            raise ValueError("Background backend was not frozen at Evaluation admission.")
        backend = self._backend(fixed, "background")
        binding = fixed["backend_binding"]
        if encode(backend.open(binding["config"], binding["credentials"])) != encode(fixed["backend_description"]):
            raise ValueError("Background Backend open/describe identity differs.")
        sdk = freeze_candidate_sdk(self.store)
        resolutions = {}
        for name, program in programs.items():
            resolution = {"format": _BACKGROUND_FORMAT, "implementation": self.implementation, **fixed,
                          "background_program": name, "sdk": sdk,
                          "program": program["program"], "options": program["options"], "resources": [],
                          "service_journal_id": service_journal_id}
            probe_id = "preflight:" + request_digest({"journal": service_journal_id, "background": name})
            probe = backend.prepare(self._input(resolution, probe_id, "background"), [])
            record_preparation(self.store, service_journal_id,
                               step_key="background-preflight:" + request_digest(probe), prepared=probe)
            if not probe["ready"]:
                raise ValueError("Background backend is not ready: " + encode(probe["issues"]))
            resolutions[name] = resolution
        return resolutions

    def _service(self, journal_id, params):
        params = json_copy(params)
        if not isinstance(params, dict) or set(params) != {"participant", "candidate", "task"}:
            raise ValueError("Invalid start_candidate arguments.")
        if not isinstance(params["participant"], str):
            raise ValueError("Candidate participant must be a string.")
        text(params["candidate"], "candidate")
        text(params["task"], "task")
        journal = lookup_request(self.store, journal_id)
        if (journal["evaluation_run_id"] != self.run_id or journal["channel"] != "service"
            or journal["method"] != "start_candidate" or encode(journal["params"]) != encode(params)):
            raise ValueError("Candidate startup requires its original authorized service request.")
        actor = read_actor(self.store, journal["actor_run_id"])
        if actor["role"] != "procedure" or actor["managed"]:
            raise ValueError("Only the admitted procedure starts Candidates through this bridge.")
        return journal, params

    def _bindings(self, params):
        run = read_evaluation(self.store, self.run_id)
        with database(self.store) as db:
            db.execute("BEGIN")
            candidate = _candidate_definition(
                db, get_run(db, self.run_id), params["participant"], params["candidate"],
            )["spec"]
            fixed_definition(db, params["task"], "Task")
        implementation = next((item for item in candidate["implementations"] if item["task"] == params["task"]), None)
        if implementation is None:
            raise ValueError("Candidate has no implementation for this Task.")
        return run, implementation["bindings"]

    def _resolution(self, run, participant, binding, journal_id):
        runtime = run["runtime"]
        key = runtime["participants"].get(participant, {}).get("candidate")
        expected = runtime["backends"].get(key)
        if self.backend is None or expected is None:
            raise CandidateStartUnavailable("The participant has no Candidate backend for this ProgramBinding.")
        live_binding = self.backend.binding(self.store)
        if (not _candidate_backend_binding_matches(live_binding, expected)
                if isinstance(self.backend, CandidateDockerBackend)
                else encode(live_binding) != encode(expected)):
            raise ValueError("Selected Candidate provider does not match RuntimeSettings participant.candidate.")
        backend_binding = (_canonical_candidate_backend_binding(live_binding)
                           if isinstance(self.backend, CandidateDockerBackend) else expected)
        description = json_copy(self.backend.open(expected["config"], expected["credentials"]))
        if encode(description) != encode(self.backend.describe()):
            raise ValueError("Candidate Backend open/describe identity differs.")
        return {"format": _FORMAT, "implementation": self.implementation, "backend_key": key,
            "backend_binding": backend_binding, "backend_description": description, "sdk": freeze_candidate_sdk(self.store),
            "program": binding["program"], "options": binding["options"], "resources": [], "service_journal_id": journal_id}

    @staticmethod
    def _input(resolution, actor_id, role="candidate"):
        return {"program": resolution["program"], "sdk": resolution["sdk"], "resources": resolution["resources"],
            "start": {"message_id": "program-started:" + actor_id, "sequence": 1,
                "payload": {"type": "program_started", "program_run_id": actor_id, "role": role,
                            "options": resolution["options"]}}}

    def start_candidate(self, service_journal_id, params):
        journal, params = self._service(service_journal_id, params)
        run, bindings = self._bindings(params)
        identity = "candidate:" + journal["journal_id"]
        with database(self.store) as db:
            exists = db.execute("SELECT 1 FROM evaluation_candidate_runs WHERE id=?", (identity,)).fetchone()
        if exists:
            candidate = read_candidate_run(self.store, identity)
            if any(candidate[key] != value for key, value in {"evaluation_run_id": self.run_id,
                "participant": params["participant"], "candidate_version": params["candidate"], "task_version": params["task"]}.items()):
                raise ValueError("Original Candidate run differs from its service identity.")
        else:
            if run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None:
                raise ValueError("Candidate startup requires an active admitted Evaluation.")
            resolutions, program_budgets = {}, {}
            with read_database(self.store) as db:
                evaluation = fixed_definition(db, run["evaluation"], "Evaluation")["spec"]
                counted = any(limit["meter"] == EXECUTION_COUNT_METER and limit.get("participant") in (None, params["participant"])
                              for limit in evaluation["budget"]["limits"])
            # All effect-free readiness probes finish before allocating actors.
            # Budgeted startup holds capacity against the original actor input.
            # Unbudgeted readiness uses a placeholder as before.
            for name, binding in bindings.items():
                if binding["kind"] != "program":
                    continue
                resolution = self._resolution(run, params["participant"], binding, journal["journal_id"])
                digest = request_digest({"run": identity, "binding": name})
                actor_id = ("actor-" if counted else "preflight:") + digest
                native = self._input(resolution, actor_id)
                probe = self.backend.prepare(native, [])
                record_preparation(self.store, journal["journal_id"], step_key="candidate-preflight:" + request_digest(probe), prepared=probe)
                if not probe["ready"]:
                    raise CandidateStartUnavailable("Candidate backend is not ready: " + encode(probe["issues"]))
                resolutions[name] = resolution
                if counted:
                    if not callable(getattr(self.backend, "budget_usage", None)):
                        raise BudgetAdmissionRejected("Candidate backend cannot confirm final execution count.")
                    program_budgets[name] = {"actor_id": actor_id, "input": native, "prepared": probe}
            candidate = admit_candidate(self.store, self.run_id, params["participant"], params["candidate"], params["task"],
                                        candidate_run_id=identity, resolutions=resolutions, _program_budgets=program_budgets)
        if not self._stage_program_budgets(candidate):
            raise BudgetAdmissionRejected("The limited Candidate preparation was rejected.")
        for actor_id in candidate["bindings"].values():
            actor = read_actor(self.store, actor_id)
            if not actor["managed"]:
                with database(self.store) as db:
                    active = _can_deliver_program(db, actor_id)
                if active:
                    self.ensure(actor_id)
        return read_candidate_run(self.store, identity)

    def _actor(self, actor_id):
        actor = read_actor(self.store, actor_id)
        if actor["role"] == "background":
            return self._background_actor(actor)
        if actor["evaluation_run_id"] != self.run_id or actor["role"] != "candidate" or actor["managed"]:
            raise ValueError("Candidate execution requires this Evaluation's ProgramBinding actor.")
        resolution = actor["resolution"]
        if resolution.get("format") != _FORMAT or resolution.get("implementation") != self.implementation:
            raise ValueError("Candidate execution resolution differs from this fixed runtime implementation.")
        candidate = read_candidate_run(self.store, actor["candidate_run_id"])
        _, bindings = self._bindings({"participant": candidate["participant"], "candidate": candidate["candidate_version"],
                                     "task": candidate["task_version"]})
        binding = bindings[actor["binding"]]
        if (encode(resolution["program"]) != encode(binding["program"]) or encode(resolution["options"]) != encode(actor["options"])
            or resolution["resources"] != []):
            raise ValueError("Candidate resolution differs from its declared ProgramBinding.")
        runtime = read_evaluation(self.store, self.run_id)["runtime"]
        key = runtime["participants"].get(actor["participant"], {}).get("candidate")
        runtime_binding = runtime["backends"].get(key)
        binding_matches = (_candidate_backend_binding_matches(runtime_binding, resolution["backend_binding"])
            if isinstance(self.backend, CandidateDockerBackend)
            else encode(runtime_binding) == encode(resolution["backend_binding"]))
        if key != resolution["backend_key"] or not binding_matches:
            raise ValueError("Candidate resolution differs from its fixed RuntimeSettings.")
        journal, _ = self._service(resolution["service_journal_id"], {"participant": candidate["participant"],
            "candidate": candidate["candidate_version"], "task": candidate["task_version"]})
        if candidate["id"] != "candidate:" + journal["journal_id"]:
            raise ValueError("Candidate resolution belongs to another startup cause.")
        return actor, resolution

    def _background_actor(self, actor):
        resolution = actor["resolution"]
        if (actor["evaluation_run_id"] != self.run_id or actor["managed"] or actor["candidate_run_id"] is not None
                or actor["prepare_index"] is not None or actor["measurement_id"] is None or actor["binding"] is None):
            raise ValueError("Background execution requires this Evaluation's measurement-owned program actor.")
        if resolution.get("format") != _BACKGROUND_FORMAT or resolution.get("implementation") != self.implementation:
            raise ValueError("Background execution resolution differs from this fixed runtime implementation.")
        measurement = read_measurement(self.store, actor["measurement_id"])
        version, name = measurement["task_instance_version"], actor["binding"]
        if (measurement["evaluation_run_id"] != self.run_id or measurement["participant"] != actor["participant"]
                or actor["definition_version"] != version
                or actor["definition_pointer"] != "/spec/background/programs/" + _escape(name)
                or not any(item["source_key"] == "background:" + name and item["actor_run_id"] == actor["run_id"]
                           for item in measurement["assignments"])):
            raise ValueError("Background actor does not own its original measurement assignment.")
        with database(self.store) as db:
            instance = fixed_definition(db, version, "TaskInstance")["spec"]
        program = instance["background"]["programs"].get(name)
        if (program is None or resolution.get("background_program") != name
                or encode(resolution.get("program")) != encode(program["program"])
                or encode(resolution.get("options")) != encode(program["options"])
                or encode(actor["options"]) != encode(program["options"]) or resolution.get("resources") != []):
            raise ValueError("Background resolution differs from its declared BackgroundProgram.")
        run = read_evaluation(self.store, self.run_id)
        fixed = run["resolution"].get("interaction", {}).get("background_provider")
        if encode(fixed) != encode({key: resolution.get(key) for key in ("backend_binding", "backend_description")}):
            raise ValueError("Background resolution differs from the trusted Evaluation provider.")
        journal = self._measure_journal(resolution["service_journal_id"], run)
        if (encode(measurement["submission"]) != encode({"evaluation_run_id": self.run_id,
                "actor_run_id": journal["actor_run_id"], "request": journal["params"]["request"]})
                or journal["accepted_at"] > measurement["created_at"]):
            raise ValueError("Background resolution belongs to another measurement startup cause.")
        return actor, resolution

    def _links(self, actor):
        links = [{"kind": "evaluation_run", "id": self.run_id}, {"kind": "program_run", "id": actor["run_id"]}]
        if actor["role"] == "background":
            links.append({"kind": "measurement", "id": actor["measurement_id"]})
        return links

    def _saved(self, actor, resolution):
        submission = actor["role"] + "-program:" + actor["run_id"]
        with database(self.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                (resolution["backend_description"]["backend_id"], submission)).fetchone()
        if row is None:
            return None
        execution = read_execution(self.store, row[0])
        expected = {"backend_binding": resolution["backend_binding"], "backend_description": resolution["backend_description"],
                    "input": self._input(resolution, actor["run_id"], actor["role"]),
                    "cause_journal_id": resolution["service_journal_id"]}
        if (any(encode(execution[key]) != encode(value) for key, value in expected.items())
                or any(link not in execution["links"] for link in self._links(actor))):
            raise ValueError("Saved Candidate execution differs from its original actor resolution.")
        # A controller can exit after the native state transaction but before
        # its physical-end receipt. Recover that receipt before any later
        # observation changes updated_at, including cached terminal results.
        from ._evaluation_wall_time import observe_wall_time_program_end

        observe_wall_time_program_end(self.store, self.run_id, execution)
        return execution

    def _record(self, actor, execution, state, backend):
        from ._evaluation_wall_time import observe_wall_time_program_end

        state = json_copy(state)
        if state.get("uncertainty") and state.get("status") != execution["state"]["status"]:
            state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
        execution = update_execution(self.store, execution["execution_id"], state=state)
        observe_wall_time_program_end(self.store, self.run_id, execution)
        acquired = None
        try:
            if type(backend) is CandidateDockerBackend:
                acquired = backend._observed_result(execution["submission_id"], state)
            if acquired is None:
                acquired = backend.submission_result(execution["submission_id"])
            acquired = json_copy(acquired)
            _result(acquired, execution["backend_description"])
            if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]:
                self._drain_output(actor, execution, backend)
            else:
                # Result acquisition can race ahead of the earlier state query.
                # No value is published before actual terminal/channel evidence:
                # an acquired value is immutable and cannot be made pending later.
                acquired = {"status": "pending", "usage": acquired["usage"],
                            "issues": [*acquired["issues"], "Candidate terminal state and output drain are not confirmed."]}
        except (OSError, TimeoutError):
            acquired = {"status": "pending", "usage": [] if acquired is None else acquired["usage"],
                        "issues": ["Original Candidate result/channel acquisition is still pending."]}
        execution = update_execution(self.store, execution["execution_id"], result=acquired)
        return self._confirm_result(actor, execution, backend)

    def _drain_output(self, actor, execution, backend):
        """Acquire the terminal guardian's complete bounded output before settling.

        Each message commits separately, so interrupted reads resume at the Core
        high watermark. An empty page confirms exhaustion, including exact page
        multiples. The provider confirms terminal only after stdout and sandbox
        descendants have ended; a no-process tombstone has an empty saved stream.
        """
        config = execution["backend_binding"]["config"]
        maximum = config.get("max_messages") if isinstance(config, dict) else None
        if type(maximum) is not int or not 1 <= maximum <= 100000:
            raise ValueError("Candidate runtime lacks its fixed output message bound.")
        with database(self.store) as db:
            last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM evaluation_program_messages WHERE actor_run_id=? AND direction='inbound'",
                              (actor["run_id"],)).fetchone()[0]
        if last > maximum:
            raise ValueError("Saved Candidate output exceeds its fixed runtime message bound.")
        remaining = maximum - last
        while True:
            limit = min(100, remaining + 1)
            page = backend.poll_output(execution["submission_id"], after_sequence=last, limit=limit)
            if not isinstance(page, list) or len(page) > limit:
                raise ValueError("Malformed Candidate terminal output page.")
            if not page:
                return
            if len(page) > remaining:
                raise ValueError("Candidate output exceeds its fixed runtime message bound.")
            for value in page:
                if not isinstance(value, dict) or type(value.get("sequence")) is not int or value["sequence"] != last + 1:
                    raise ValueError("Candidate terminal output does not extend its saved sequence.")
                message = record_program_message(self.store, actor["run_id"], "inbound", value)
                last = message["sequence"]
                remaining -= 1

    def _actor_state(self, actor, execution):
        record_actor_state(self.store, actor["run_id"], {"status": execution["state"]["status"],
            "uncertainty": execution["state"]["uncertainty"], "execution_ids": [execution["execution_id"]], "candidates": None})
        return execution

    def _confirm_result(self, actor, execution, backend=None):
        self._actor_state(actor, execution)
        if (actor["role"] != "candidate" or EXECUTION_COUNT_METER not in execution["backend_description"]["meters"]
                or execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]):
            return execution
        hold = find_budget_reservation(self.store, execution["backend_id"], execution["submission_id"])
        if hold is None or hold["closed_at"] is not None:
            return execution
        if hold["execution_id"] != execution["execution_id"]:
            raise ValueError("Final Candidate metering requires the original staged execution.")
        if backend is None:
            backend = self._backend(actor["resolution"], actor["role"])
        try:
            costs = json_copy(backend.budget_usage(execution["submission_id"], execution["backend_execution_id"]))
        except (OSError, TimeoutError):
            return execution
        if costs is None:
            return execution
        if not isinstance(costs, list) or len(costs) > 1:
            raise ValueError("Candidate must report at most one native container start.")
        if not costs and (execution["backend_execution_id"] is not None or execution["state"]["status"] != "cancelled"):
            raise ValueError("Zero Candidate usage requires cancellation before native dispatch.")
        for cost in costs:
            _usage(cost)
            if cost["meter"] != EXECUTION_COUNT_METER or cost["amount"] != 1 or execution["backend_execution_id"] is None:
                raise ValueError("Candidate cost must confirm one original native container start.")
        known = [cost for cost in execution["result"]["usage"] if cost["meter"] == EXECUTION_COUNT_METER]
        if any(cost not in costs for cost in known):
            raise ValueError("Final Candidate metering disagrees with its original usage.")
        if costs and not known:
            execution = update_execution(self.store, execution["execution_id"], result={**execution["result"], "usage": costs})
        with read_database(self.store) as db:
            participants, measurements = _linked_scope(db, execution, self.run_id)
        for cost in costs:
            attribute_usage(self.store, self.run_id, cost["cost_id"], execution_id=execution["execution_id"],
                            participants=sorted(participants), measurement_ids=sorted(measurements))
        settle_execution_budget(self.store, hold["reservation_id"], final_cost_ids=[cost["cost_id"] for cost in costs],
            metering_evidence={"complete": True, "execution_id": execution["execution_id"], "method": "budget_usage",
                               "backend_execution_id": execution["backend_execution_id"]})
        return read_execution(self.store, execution["execution_id"])

    def _hold(self, actor, resolution):
        description = resolution["backend_description"]
        if actor["role"] != "candidate" or EXECUTION_COUNT_METER not in description["meters"]:
            return None
        return find_budget_reservation(self.store, description["backend_id"], "candidate-program:" + actor["run_id"])

    def _no_dispatch(self, actor):
        if actor["state"] is None or actor["state"]["execution_ids"] or candidate_no_dispatch_proof(self.store, actor["run_id"]) is None:
            return None
        return {"execution_id": None, "state": actor["state"], "result": {"status": "unavailable"}}

    def _stage(self, hold, execution):
        if hold is not None:
            stage_budget_submission(self.store, hold["reservation_id"], execution_id=execution["execution_id"],
                                    applied_limits=hold["plan"]["applied_limits"])

    def _stage_program_budgets(self, candidate):
        """Finish every limited preparation before any of these bindings starts."""
        from ._evaluation_lifecycle import begin_candidate_close

        if self.backend is None or EXECUTION_COUNT_METER not in self.backend.describe()["meters"]:
            return True
        for actor_id in candidate["bindings"].values():
            if read_actor(self.store, actor_id)["managed"]:
                continue
            actor, resolution = self._actor(actor_id)
            hold = self._hold(actor, resolution)
            if hold is None:
                continue
            if self._no_dispatch(actor) is not None:
                begin_candidate_close(self.store, candidate["id"])
                return False
            if hold["execution_id"] is not None:
                continue
            execution = self._saved(actor, resolution)
            if execution is None:
                execution = self._prepare(actor, resolution, self._backend(resolution, actor["role"]), deliver_start=False, hold=hold)
            if execution["execution_id"] is None:
                begin_candidate_close(self.store, candidate["id"])
                return False
            self._stage(hold, execution)
        return True

    def _prepare(self, actor, resolution, backend, *, deliver_start, hold=None):
        actor_id = actor["run_id"]
        role = actor["role"]
        native = self._input(resolution, actor_id, role)
        if deliver_start:
            append_program_message(self.store, actor_id, native["start"]["message_id"], native["start"]["payload"])
        prepared = json_copy(backend.prepare(native, [] if hold is None else hold["plan"]["applied_limits"]))
        if hold is not None:
            _prepared(prepared)
            if prepared["ready"]:
                original = hold["input"]["prepared"]
                _value(prepared["request"], resolution["backend_description"]["request_schema"], "Limited Candidate request")
                if (prepared["versions"] != original["versions"] or prepared["estimates"] != original["estimates"]
                        or prepared["request"]["input"] != native):
                    raise ValueError("Limited Candidate preparation differs from the fixed startup or estimate.")
        record_preparation(self.store, resolution["service_journal_id"],
                           step_key=role + "-ready:" + request_digest(prepared), prepared=prepared)
        if not prepared["ready"]:
            if hold is not None:
                reject_budget_preparation(self.store, hold["reservation_id"], prepared=prepared)
                return self._no_dispatch(read_actor(self.store, actor_id))
            raise ValueError("Original Candidate preparation is not ready: " + encode(prepared["issues"]))
        return prepare_execution(self.store, submission_id=role + "-program:" + actor_id,
            backend_binding=resolution["backend_binding"], backend_description=resolution["backend_description"],
            input=native, prepared=prepared, cause_journal_id=resolution["service_journal_id"],
            links=self._links(actor))

    def ensure(self, actor_id):
        actor, resolution = self._actor(actor_id)
        rejected = self._no_dispatch(actor)
        if rejected is not None:
            return rejected
        execution = self._saved(actor, resolution)
        if execution is not None and execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]:
            if execution["result"]["status"] in ("available", "unavailable"):
                return self._confirm_result(actor, execution)
            return self.observe(actor_id)
        with database(self.store) as db:
            active = _can_deliver_program(db, actor_id)
        if not active:
            return self.observe(actor_id, cancel=True)
        if actor["role"] == "background":
            measurement = read_measurement(self.store, actor["measurement_id"])
            if measurement["status"] not in ("preparing", "running"):
                return self.observe(actor_id, cancel=execution is None)
        backend = self._backend(resolution, actor["role"])
        hold = self._hold(actor, resolution)
        if hold is not None and (execution is None or execution["backend_execution_id"] is None):
            candidate = read_candidate_run(self.store, actor["candidate_run_id"])
            if not self._stage_program_budgets(candidate):
                return self.observe(actor_id, cancel=True)
            execution = self._saved(actor, resolution)
            native = execution["input"]
            append_program_message(self.store, actor_id, native["start"]["message_id"], native["start"]["payload"])
        elif execution is None:
            execution = self._prepare(actor, resolution, backend, deliver_start=True)
        if actor["role"] == "background":
            observe_execution_use(self.store, [actor["measurement_id"]], execution["execution_id"])
        return self._record(actor, execution, backend.submit(execution["submission_id"], execution["request"]), backend)

    def observe(self, actor_id, cancel=False):
        if type(cancel) is not bool:
            raise ValueError("cancel must be a boolean.")
        actor, resolution = self._actor(actor_id)
        rejected = self._no_dispatch(actor)
        if rejected is not None:
            return rejected
        execution = self._saved(actor, resolution)
        hold = self._hold(actor, resolution)
        if execution is None:
            if not cancel:
                raise ValueError("Candidate has no prepared execution; observation cannot allocate one.")
            # Admission may have committed before preparation. Record only the
            # original ready intent, then ask the provider for its no-dispatch
            # tombstone. No startup envelope is queued and submit is never called.
            execution = self._prepare(actor, resolution, self._backend(resolution, actor["role"]), deliver_start=False, hold=hold)
            if execution["execution_id"] is None:
                return execution
        if (execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]
            and execution["result"]["status"] in ("available", "unavailable")):
            return self._confirm_result(actor, execution)
        backend = self._backend(resolution, actor["role"])
        if cancel:
            self._stage(hold, execution)
            state = backend.cancel_submission(execution["submission_id"], execution["request"])
        else:
            state = backend.inspect(execution["submission_id"], execution["backend_execution_id"])
        return self._record(actor, execution, state, backend)

    def try_combined_read(self, actor_id):
        """Experimental hot path for an already confirmed running original Candidate.

        The normal ensure/receive cycle is available whenever this method
        returns None. The second item of a result confirms one page was acquired
        and committed to Core during this cycle.
        """
        if not self._combined_reads or type(self.backend) is not CandidateDockerBackend:
            return None
        actor, resolution = self._actor(actor_id)
        if actor["role"] != "candidate":
            return None
        execution = self._saved(actor, resolution)
        if (execution is None or execution["state"]["status"] != "running"
            or execution["state"]["uncertainty"] or not execution["backend_execution_id"]):
            return None
        with database(self.store) as db:
            if not _can_deliver_program(db, actor_id):
                return None
            last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM evaluation_program_messages WHERE actor_run_id=? AND direction='inbound'",
                              (actor_id,)).fetchone()[0]
        backend = self._backend(resolution, actor["role"])
        observed = backend._inspect_and_poll(execution["submission_id"], execution["request"],
                                             execution["backend_execution_id"], after_sequence=last, limit=100)
        if observed is None:
            return None
        state, page = observed
        execution = self._record(actor, execution, state, backend)
        if page is None:
            return execution, False
        for value in page:
            if type(value) is not dict or type(value.get("sequence")) is not int or value["sequence"] != last + 1:
                raise ValueError("Combined Candidate output does not extend its saved sequence.")
            message = record_program_message(self.store, actor_id, "inbound", value)
            last = message["sequence"]
        return execution, True

    def deliver(self, actor_id, envelope):
        actor, resolution = self._actor(actor_id)
        envelope = json_copy(envelope)
        allowed = authorized_program_input(self.store, actor_id, envelope.get("message_id"))
        if allowed is None:
            return None
        if encode(allowed) != encode(envelope):
            raise ValueError("Candidate delivery differs from its exact authorized ledger envelope.")
        execution = self._saved(actor, resolution)
        if execution is None:
            raise ValueError("Delivery cannot allocate a missing Candidate execution.")
        backend = self._backend(resolution, actor["role"])
        try:
            return backend.deliver_input(execution["submission_id"], allowed)
        except (OSError, TimeoutError):
            self._channel_unconfirmed(actor, execution, "delivery")
            return {"message_id": envelope["message_id"], "sequence": envelope["sequence"], "phase": "unconfirmed"}

    def replay(self, actor_id, envelope, *, replay_id):
        """Send one private resume attempt after rechecking current authority."""
        from ._candidate_channel_store import validate_replay_id

        replay_id = validate_replay_id(replay_id)
        actor, resolution = self._actor(actor_id)
        envelope = json_copy(envelope)
        allowed = authorized_program_input(self.store, actor_id, envelope.get("message_id"))
        if allowed is None:
            return None
        if encode(allowed) != encode(envelope):
            raise ValueError("Candidate replay differs from its exact authorized ledger envelope.")
        execution = self._saved(actor, resolution)
        if execution is None:
            raise ValueError("Replay cannot allocate a missing Candidate execution.")
        backend = self._backend(resolution, actor["role"])
        try:
            return backend.replay_input(execution["submission_id"], allowed, replay_id=replay_id)
        except (OSError, TimeoutError):
            self._channel_unconfirmed(actor, execution, "replay")
            return {"replay_id": replay_id, "message_id": envelope["message_id"],
                    "sequence": envelope["sequence"], "phase": "unconfirmed"}

    def _channel_unconfirmed(self, actor, execution, operation):
        # Losing the private channel does not erase a prior actual terminal wait.
        # For an active process retain the original identity and uncertainty.
        if execution["state"]["status"] not in _TERMINAL:
            state = {**execution["state"], "uncertainty": True, "native": {"channel_unconfirmed": operation}}
            execution = update_execution(self.store, execution["execution_id"], state=state)
            self._actor_state(actor, execution)

    def receive(self, actor_id, after_sequence=0):
        actor, resolution = self._actor(actor_id)
        if self._no_dispatch(actor) is not None:
            return read_program_messages(self.store, actor_id, direction="inbound", after_sequence=after_sequence, limit=100)
        execution = self._saved(actor, resolution)
        if execution is None:
            raise ValueError("Receive cannot allocate a missing Candidate execution.")
        # Validate the caller's cursor before native I/O. Fetch after the Core
        # high watermark, not after an arbitrary caller cursor, to retain gaps.
        read_program_messages(self.store, actor_id, direction="inbound", after_sequence=after_sequence, limit=100)
        with database(self.store) as db:
            last = db.execute("SELECT COALESCE(MAX(sequence),0) FROM evaluation_program_messages WHERE actor_run_id=? AND direction='inbound'",
                              (actor_id,)).fetchone()[0]
        backend = self._backend(resolution, actor["role"])
        try:
            values = backend.poll_output(execution["submission_id"], after_sequence=last, limit=100)
        except (OSError, TimeoutError):
            self._channel_unconfirmed(actor, execution, "receive")
            values = []
        for value in values:
            record_program_message(self.store, actor_id, "inbound", value)
        return [item["envelope"] for item in read_program_messages(self.store, actor_id, direction="inbound",
                                                                  after_sequence=after_sequence, limit=100)]

    def measurement_use(self, actor_id, measurement_id, finished=False):
        if type(finished) is not bool:
            raise ValueError("finished must be a boolean.")
        actor, resolution = self._actor(actor_id)
        execution = self._saved(actor, resolution)
        if execution is None:
            raise ValueError("Measurement use cannot allocate a missing Candidate execution.")
        with database(self.store) as db:
            measurement = db.execute("SELECT candidate_run_id,evaluation_run_id FROM evaluation_measurements WHERE measurement_id=?",
                                     (measurement_id,)).fetchone()
            assignment = db.execute("SELECT 1 FROM evaluation_control_assignments WHERE measurement_id=? AND actor_run_id=?",
                                    (measurement_id, actor_id)).fetchone()
        if measurement is None or measurement["evaluation_run_id"] != self.run_id or assignment is None:
            raise ValueError("Measurement use belongs to another Candidate or binding.")
        if actor["role"] == "background":
            if actor["measurement_id"] != measurement_id:
                raise ValueError("Background execution use belongs to another measurement.")
        else:
            if measurement["candidate_run_id"] != actor["candidate_run_id"]:
                raise ValueError("Measurement use belongs to another Candidate or binding.")
            add_execution_links(self.store, execution["execution_id"], [{"kind": "measurement", "id": measurement_id}])
        return observe_execution_use(self.store, [measurement_id], execution["execution_id"], finished=finished)
