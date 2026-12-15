"""Trusted bridge from a journaled batch call to one native execution.

The Adapter receives no ledger path or Backend credentials. Its private broker
channel submits the original call intent; this bridge verifies that intent and
persists the native request and links before invoking the selected Backend.
"""

from __future__ import annotations

from pathlib import Path

from ._content_identity import request_digest
from ._evaluation_budget_reservations import (
    BudgetAdmissionRejected, find_budget_reservation, reject_budget_preparation, reserve_execution_budget,
    settle_execution_budget, stage_budget_submission,
)
from ._evaluation_call_updates import _request_target, link_call_executions
from ._evaluation_calls import _get_call, _intent
from ._evaluation_executions import (
    _prepared, _usage, _value, prepare_execution, read_execution, record_preparation, update_execution,
)
from ._evaluation_execution_deadlines import execution_deadline, hard_terminal, prepare_guarded, require_window, validate_preparation
from ._evaluation_records import _guard, _shape, _snapshot, _value_issues
from ._evaluation_requests import lookup_request
from ._evaluation_store import fixed_definition, get_run, json_copy, read_json, text
from ._evaluation_usage_allocations import attribute_usage
from ._experiment_store import database, encode
from ._execution_use_runtime import observe_execution_use
from .definition_resources import verify_resource
from .function_runtime import _raw_result
from .sdk.journal import RequestJournal
from .sdk.protocol import decode_json


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_INTENT = {"provider_id", "system_id", "connection_id", "call_id", "assignment_id",
           "revision", "message", "initial", "config", "submission_id"}
_MAX_OUTPUT = 1024 * 1024


def _cumulative_limits(evaluation, description):
    return [limit for limit in evaluation["budget"]["limits"]
            if limit["meter"] not in ("trial_count", "wall_time_seconds")
            and limit["meter"] in description["meters"]]


def _budget_rejection(call_id):
    return {"call_id": call_id, "status": "rejected", "uncertainty": False, "uncertain_about": [],
            "result_status": "unavailable", "error": {"code": "backend_error",
                "message": "The batch execution could not pass budget admission.", "details": {}}}


def _pointer(value, pointer):
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("Batch resource selectors must be nonempty JSON Pointers.")
    for token in pointer[1:].split("/"):
        # Reject misspelled escapes instead of silently selecting another value.
        remainder = token.replace("~0", "").replace("~1", "")
        if "~" in remainder:
            raise ValueError("Invalid batch resource JSON Pointer escape.")
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            if not token.isascii() or not token.isdecimal() or (len(token) > 1 and token[0] == "0"):
                raise ValueError("Batch resource array selector must be a canonical index.")
            index = int(token)
            if index >= len(value):
                raise ValueError("Batch resource selector is outside its array.")
            value = value[index]
        elif isinstance(value, dict) and token in value:
            value = value[token]
        else:
            raise ValueError("Batch resource selector does not exist in the fixed input.")
    return value


def native_batch_input(store, environment, *, initial, arguments):
    """Resolve this batch Adapter's config and explicit resource grants only."""
    config = _shape(environment["config"], ("backend", "worker_command", "resource_pointers"),
                    label="batch Environment.config")
    text(config["backend"], "batch backend key")
    command, pointers = config["worker_command"], config["resource_pointers"]
    if not isinstance(command, list) or not command or not all(isinstance(item, str) and "\x00" not in item for item in command):
        raise ValueError("Batch worker_command must be a nonempty string array without NUL.")
    text(command[0], "batch worker executable")
    if not isinstance(pointers, list) or not all(isinstance(item, str) for item in pointers) or len(set(pointers)) != len(pointers):
        raise ValueError("Batch resource_pointers must be an array of unique JSON Pointers.")
    value = json_copy({"initial": initial, "arguments": arguments})
    resources = []
    for pointer in pointers:
        resource = _pointer(value, pointer)
        if (not isinstance(resource, dict) or resource.get("class") not in ("File", "Directory")
                or set(resource) != {"class", "ref"}):
            raise ValueError("A selected batch resource must be a FileRef or DirectoryRef.")
        with database(store) as db:
            verify_resource(db, resource)
        if resource not in resources:
            resources.append(resource)
    return {"source": environment["implementation"]["source"], "command": command,
            "stdin": value, "resources": resources}


class BatchExecutionBroker:
    """One authenticated Adapter deployment and fixed Environment/Backend pair.

    The enclosing host owns authentication of the private broker channel.
    Inspect never allocates work. Submit may resume an existing native submission
    under its original identity; it cannot create a replacement execution.
    """

    def __init__(self, store, *, environment_version, provider_id, deployment, coordinator_id, backend,
                 budget_description=None):
        self.store, self.backend = store, backend
        self.budget_description = json_copy(budget_description)
        self.environment_version = text(environment_version, "environment_version")
        self.provider_id = text(provider_id, "provider_id")
        self.coordinator_id = text(coordinator_id, "coordinator_id")
        self.binding = json_copy({"provider_id": provider_id, "deployment": deployment})
        if not isinstance(deployment, dict):
            raise ValueError("Batch deployment must be an object.")

    def _description(self):
        value = json_copy(self.backend.describe())
        if self.budget_description is not None and encode(value) != encode(self.budget_description):
            raise ValueError("Batch Backend capabilities differ from the admitted budget configuration.")
        return value

    def _matches_binding(self, binding):
        return encode(self.backend.binding(self.store)) == encode(binding)

    def _authorize(self, intent):
        intent = json_copy(intent)
        _shape(intent, _INTENT, label="batch execution intent")
        with database(self.store) as db:
            db.execute("BEGIN")
            call = dict(_get_call(db, intent["call_id"]))
            journal = _intent(db, call["call_id"])
            if journal is None:
                raise ValueError("Batch execution requires a prepared Core call intent.")
            if call["environment_version"] != self.environment_version:
                raise ValueError("Batch call belongs to a different Environment.")
            _guard(db, self.coordinator_id, call["system_id"])
            marker = journal["progress"].get("adapter_transport")
            if marker is None or encode(marker.get("binding")) != encode(self.binding):
                raise ValueError("Batch call has no matching fixed Adapter transport binding.")
            environment = fixed_definition(db, self.environment_version, "Environment")["spec"]
            connection = db.execute("SELECT initial_blob FROM evaluation_connections WHERE connection_id=?",
                                    (call["connection_id"],)).fetchone()
            participant = db.execute("SELECT participant FROM evaluation_measurements WHERE measurement_id=?",
                                     (call["measurement_id"],)).fetchone()[0]
            evaluation = fixed_definition(db, get_run(db, call["evaluation_run_id"])["evaluation_version"], "Evaluation")["spec"]
            expected = {"provider_id": self.provider_id, "system_id": call["system_id"],
                        "call_id": call["call_id"], "initial": read_json(db, connection["initial_blob"]),
                        "config": environment["config"], **journal["params"],
                        "submission_id": "batch:" + self.provider_id + ":" + call["call_id"]}
            if encode(intent) != encode(expected):
                raise ValueError("Batch intent differs from the original checked call and connection.")
            interface = fixed_definition(db, environment["environment_interface"], "EnvironmentInterface")["spec"]
        native = native_batch_input(self.store, environment, initial=intent["initial"],
                                    arguments=intent["message"]["payload"]["arguments"])
        binding = environment["backends"].get(environment["config"]["backend"])
        if binding is None or not self._matches_binding(binding):
            raise ValueError("Batch Backend differs from the fixed Environment backend binding.")
        return intent, call, journal, binding, native, interface["operations"][call["operation"]]["result_schema"], evaluation, participant

    def _budget_journal(self, binding):
        identity = request_digest({"provider": self.provider_id, "environment": self.environment_version})
        path = Path(self.store) / ".batch-broker" / identity.replace(":", "_") / "budget.sqlite3"
        return RequestJournal(path, provider_id=self.provider_id, binding={
            "adapter": self.binding, "environment": self.environment_version, "backend": binding, "implementation": 1,
        })

    def _budget_claim(self, binding, submission):
        return self._budget_journal(binding).claim(
            {"id": request_digest(submission), "method": "budget", "params": {"submission_id": submission}},
            {"mode": "action", "revision": "batch-budget-v1"},
        )

    def _prepare_metered(self, intent, call, journal, binding, native, description, participant, limits, execution):
        submission = intent["submission_id"]
        journal_id = journal["journal_id"]
        reservation = find_budget_reservation(self.store, description["backend_id"], submission)
        if reservation is None:
            if execution is not None:
                raise ValueError("Metered batch execution has no original budget reservation.")
            if not callable(getattr(self.backend, "budget_usage", None)):
                raise BudgetAdmissionRejected("Batch Backend cannot confirm final usage.")
            baseline = self._budget_preparation(journal_id, "batch:budget:initial", native, [])
            if not baseline["ready"]:
                raise BudgetAdmissionRejected("Initial batch preparation was rejected.")
            hard_grants = {limit["meter"]: baseline["estimates"][limit["meter"]] for limit in limits
                           if limit["enforcement"] == "hard" and limit["meter"] in baseline["estimates"]
                           and limit.get("participant", participant) == participant}
            reservation = reserve_execution_budget(self.store, call["evaluation_run_id"],
                reservation_id="batch-budget:" + request_digest([description["backend_id"], submission]),
                submission_id=submission, backend_description=description, input=native, prepared=baseline,
                participants=[participant], measurement_ids=[call["measurement_id"]], hard_grants=hard_grants)
        reservation_id = reservation["reservation_id"]
        if reservation["closing"] is not None and reservation["closing"]["kind"] == "preparation_rejected":
            raise BudgetAdmissionRejected("Original limited batch preparation was rejected.")
        applied = reservation["plan"]["applied_limits"]
        if reservation["execution_id"] is not None:
            if execution is None or reservation["execution_id"] != execution["execution_id"]:
                raise ValueError("Original staged batch execution is missing.")
            return execution
        prepared = self._budget_preparation(journal_id, "batch:budget:limited", native, applied)
        if prepared["ready"]:
            issues = []
            if prepared["versions"] != reservation["input"]["prepared"]["versions"]:
                issues.append("Limited preparation changed fixed Backend versions.")
            try:
                _value(prepared["request"], description["request_schema"], "Limited batch request")
            except ValueError:
                issues.append("Limited preparation produced a request outside the fixed Backend schema.")
            if issues:
                prepared = {"ready": False, "issues": issues,
                            "estimates": prepared["estimates"], "versions": prepared["versions"]}
        if not prepared["ready"]:
            reject_budget_preparation(self.store, reservation_id, prepared=prepared)
            raise BudgetAdmissionRejected("Limited batch preparation was rejected.")
        execution = self._prepare_execution(intent, call, journal, binding, native, description, prepared)
        stage_budget_submission(self.store, reservation_id, execution_id=execution["execution_id"], applied_limits=applied)
        return execution

    def _budget_preparation(self, journal_id, key, native, limits):
        saved = lookup_request(self.store, journal_id)["progress"].get("execution_preparations", {}).get(key)
        if saved is not None:
            return saved
        prepared = json_copy(self.backend.prepare(native, limits))
        _prepared(prepared)
        record_preparation(self.store, journal_id, step_key=key, prepared=prepared)
        return prepared

    def _prepare_execution(self, intent, call, journal, binding, native, description, prepared):
        return prepare_execution(self.store, submission_id=intent["submission_id"],
            backend_binding=binding, backend_description=description, input=native, prepared=prepared,
            cause_journal_id=journal["journal_id"], links=[{"kind": "evaluation_run", "id": call["evaluation_run_id"]},
                {"kind": "measurement", "id": call["measurement_id"]}, {"kind": "call", "id": call["call_id"]}])

    def _settle_budget(self, execution):
        if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
            return
        reservation = find_budget_reservation(self.store, execution["backend_id"], execution["submission_id"])
        if reservation is None or reservation["closed_at"] is not None:
            return
        if reservation["execution_id"] != execution["execution_id"]:
            raise ValueError("Budget reconciliation requires the original staged batch execution.")
        try:
            final = json_copy(self.backend.budget_usage(execution["submission_id"], execution["backend_execution_id"]))
        except (OSError, TimeoutError):
            return
        if final is None:
            return
        if not isinstance(final, list):
            raise ValueError("Final batch metering must be an array of usage records.")
        reserved = {scope["meter"] for scope in reservation["plan"]["scopes"]}
        with database(self.store) as db:
            run = get_run(db, reservation["evaluation_run_id"])
            evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        meters = {item["meter"] for item in _cumulative_limits(evaluation, execution["backend_description"])}
        bills = {}
        for item in final:
            _usage(item)
            if item["meter"] not in execution["backend_description"]["meters"]:
                raise ValueError("Final batch metering reports an unregistered meter.")
            if item["meter"] not in meters:
                continue
            if item["cost_id"] in bills and encode(bills[item["cost_id"]]) != encode(item):
                raise ValueError("Final batch metering reports conflicting costs.")
            bills[item["cost_id"]] = item
        observed = [item for item in execution["result"]["usage"] if item["meter"] in meters]
        if any(encode(bills.get(item["cost_id"])) != encode(item) for item in observed):
            raise ValueError("Final batch metering disagrees with confirmed usage.")
        if bills:
            execution = update_execution(self.store, execution["execution_id"],
                result={**execution["result"], "usage": list(bills.values())})
        scope = reservation["input"]
        for cost_id in bills:
            attribute_usage(self.store, reservation["evaluation_run_id"], cost_id, execution_id=execution["execution_id"],
                            participants=scope["participants"], measurement_ids=scope["measurement_ids"])
        settle_execution_budget(self.store, reservation["reservation_id"],
            final_cost_ids=[key for key, bill in bills.items() if bill["meter"] in reserved],
            metering_evidence={"complete": True, "execution_id": execution["execution_id"],
                "method": "budget_usage", "backend_execution_id": execution["backend_execution_id"],
                "confirmed_cost_ids": sorted(bills)})

    def reconcile_budget(self, run_id):
        """Retry terminal metering independently of cached Adapter call replies."""
        with database(self.store) as db:
            pending = [row[0] for row in db.execute("""SELECT execution_id FROM evaluation_budget_reservations
                WHERE evaluation_run_id=? AND backend_id=? AND closed_at IS NULL AND execution_id IS NOT NULL""",
                (run_id, self._description()["backend_id"]))]
        for identity in pending:
            execution = read_execution(self.store, identity)
            if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
                continue
            with self._budget_claim(execution["backend_binding"], execution["submission_id"]):
                self._settle_budget(read_execution(self.store, identity))

    def _saved(self, intent, call, journal, binding, native, description):
        with database(self.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                             (description["backend_id"], intent["submission_id"])).fetchone()
        if row is None:
            return None
        execution = read_execution(self.store, row[0])
        expected = {"backend_binding": binding, "backend_description": description,
                    "input": native, "cause_journal_id": journal["journal_id"]}
        if any(encode(execution[key]) != encode(value) for key, value in expected.items()) or (
                {"kind": "call", "id": call["call_id"]} not in execution["links"]):
            raise ValueError("Saved batch execution differs from its original call intent.")
        return execution

    def _observe(self, intent, call, execution, *, submit):
        if submit:
            state = self.backend.submit(intent["submission_id"], execution["request"])
        else:
            state = self.backend.inspect(intent["submission_id"], execution["backend_execution_id"])
        state = json_copy(state)
        if state.get("uncertainty") and state.get("status") != execution["state"]["status"]:
            state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
        execution = update_execution(self.store, execution["execution_id"], state=state)
        if isinstance(execution["request"], dict) and "hard_deadline" in execution["request"]:
            from ._docker_execution_supervisor import ensure_supervised

            ensure_supervised(self.backend, execution)
        if state["status"] in _TERMINAL and not state["uncertainty"] and hard_terminal(execution):
            observe_execution_use(self.store, [call["measurement_id"]], execution["execution_id"], finished=True)
        if execution["backend_execution_id"] is not None:
            execution = update_execution(self.store, execution["execution_id"],
                                         result=self.backend.results(execution["backend_execution_id"]))
        elif state["status"] in _TERMINAL and not state["uncertainty"] and callable(getattr(self.backend, "submission_result", None)):
            # A durable pre-start refusal can have a result without ever
            # creating a native object. Acquire its original submission evidence;
            # terminal status alone does not establish result or final usage.
            execution = update_execution(self.store, execution["execution_id"],
                                         result=self.backend.submission_result(execution["submission_id"]))
        return execution

    def _finish_use(self, call, execution):
        if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"] and hard_terminal(execution):
            observe_execution_use(self.store, [call["measurement_id"]], execution["execution_id"], finished=True)

    def submit(self, intent):
        intent, call, journal, binding, native, schema, evaluation, participant = self._authorize(intent)
        description = self._description()
        execution = self._saved(intent, call, journal, binding, native, description)
        limits = _cumulative_limits(evaluation, description)
        if self._has_hard_clock(evaluation):
            with self._budget_claim(binding, intent["submission_id"]) as entry:
                denied = entry.snapshot()["terminal"]
                if denied is not None:
                    return denied["value"]
                execution = self._saved(intent, call, journal, binding, native, description)
                try:
                    deadline = execution_deadline(self.store, call["evaluation_run_id"], intent["submission_id"],
                        [{"kind": "measurement", "id": call["measurement_id"]}], journal["journal_id"])
                    if deadline is not None:
                        baseline = self._budget_preparation(journal["journal_id"], "batch:deadline:initial", native, [])
                        if not baseline["ready"]:
                            raise BudgetAdmissionRejected("Batch preparation was rejected.")
                        if execution is None:
                            guarded = prepare_guarded(self.backend, self.backend.prepare, native, baseline, deadline)
                            execution = self._prepare_execution(intent, call, journal, binding, native, description, guarded)
                        else:
                            validate_preparation(execution["prepared"], baseline, deadline)
                except BudgetAdmissionRejected:
                    # Never replace a saved execution or its unknown physical
                    # effects by an admission rejection on recovery.
                    if execution is not None:
                        raise
                    denied = {"outcome": "ok", "value": _budget_rejection(call["call_id"])}
                    entry.save_result(denied)
                    return denied["value"]
                if deadline is not None:
                    return self._dispatch(intent, call, execution, schema)
        if limits:
            with self._budget_claim(binding, intent["submission_id"]) as entry:
                denied = entry.snapshot()["terminal"]
                if denied is not None:
                    return denied["value"]
                execution = self._saved(intent, call, journal, binding, native, description)
                try:
                    execution = self._prepare_metered(intent, call, journal, binding, native, description,
                                                      participant, limits, execution)
                except BudgetAdmissionRejected:
                    denied = {"outcome": "ok", "value": _budget_rejection(call["call_id"])}
                    entry.save_result(denied)
                    return denied["value"]
                return self._dispatch(intent, call, execution, schema, metered=True)
        elif execution is None:
            prepared = json_copy(self.backend.prepare(native, []))
            record_preparation(self.store, journal["journal_id"], step_key="batch:" + request_digest(prepared), prepared=prepared)
            if not prepared["ready"]:
                raise ValueError("Batch Backend is not ready: " + encode(prepared["issues"]))
            execution = self._prepare_execution(intent, call, journal, binding, native, description, prepared)
        return self._dispatch(intent, call, execution, schema)

    @staticmethod
    def _has_hard_clock(evaluation):
        return any(item["meter"] == "wall_time_seconds" and item["enforcement"] == "hard"
                   for item in evaluation["budget"]["limits"])

    def _dispatch(self, intent, call, execution, schema, *, metered=False):
        link_call_executions(self.store, call["call_id"], [execution["execution_id"]], coordinator_id=self.coordinator_id)
        # Even after response loss the provider receives the original native ID.
        observe_execution_use(self.store, [call["measurement_id"]], execution["execution_id"])
        stopped = execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]
        if not stopped or not hard_terminal(execution) or execution["result"]["status"] in ("pending", "incomplete"):
            # Confirmed execution completion and result acquisition are separate.
            # Recover missing bytes by inspecting the original native object.
            execution = self._observe(intent, call, execution, submit=not stopped)
        self._finish_use(call, execution)
        if metered:
            self._settle_budget(execution)
        return _call_snapshot(call["call_id"], execution, schema)

    def inspect(self, intent):
        intent, call, journal, binding, native, schema, evaluation, _ = self._authorize(intent)
        description = self._description()
        metered = bool(_cumulative_limits(evaluation, description))
        if metered or self._has_hard_clock(evaluation):
            with self._budget_claim(binding, intent["submission_id"]) as entry:
                denied = entry.snapshot()["terminal"]
                if denied is not None:
                    return denied["value"]
                execution = self._saved(intent, call, journal, binding, native, description)
                if metered:
                    self._require_staged(intent, description, execution)
                return self._inspect(intent, call, execution, schema, metered=metered)
        return self._inspect(intent, call, self._saved(intent, call, journal, binding, native, description), schema)

    def _require_staged(self, intent, description, execution):
        reservation = find_budget_reservation(self.store, description["backend_id"], intent["submission_id"])
        if execution is None or reservation is None or reservation["execution_id"] != execution["execution_id"]:
            raise ValueError("Budgeted batch call has no staged native execution.")

    def _inspect(self, intent, call, execution, schema, *, metered=False):
        if execution is None:
            raise ValueError("Batch call has no prepared native execution; inspect cannot launch work.")
        link_call_executions(self.store, call["call_id"], [execution["execution_id"]], coordinator_id=self.coordinator_id)
        if (execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]
                or not hard_terminal(execution) or execution["result"]["status"] in ("pending", "incomplete")):
            execution = self._observe(intent, call, execution, submit=False)
        self._finish_use(call, execution)
        if metered:
            self._settle_budget(execution)
        return _call_snapshot(call["call_id"], execution, schema)

    def cancel(self, intent, cancel_id):
        text(cancel_id, "cancel_id")
        intent, call, journal, binding, native, schema, evaluation, _ = self._authorize(intent)
        description = self._description()
        metered = bool(_cumulative_limits(evaluation, description))
        if metered or self._has_hard_clock(evaluation):
            with self._budget_claim(binding, intent["submission_id"]) as entry:
                denied = entry.snapshot()["terminal"]
                if denied is not None:
                    return {"accepted": False, "snapshot": denied["value"]}
                execution = self._saved(intent, call, journal, binding, native, description)
                if metered:
                    self._require_staged(intent, description, execution)
                return self._cancel(intent, call, binding, execution, schema, cancel_id, metered=metered)
        return self._cancel(intent, call, binding, self._saved(intent, call, journal, binding, native, description), schema, cancel_id)

    def _cancel(self, intent, call, binding, execution, schema, cancel_id, *, metered=False):
        if execution is None:
            raise ValueError("Batch cancellation cannot create a missing native execution.")
        identity = request_digest({"provider": self.provider_id, "environment": self.environment_version})
        journal = RequestJournal(Path(self.store) / ".batch-broker" / identity.replace(":", "_") / "cancel.sqlite3",
            provider_id=self.provider_id, binding={"adapter": self.binding, "environment": self.environment_version,
                                                   "backend": binding, "implementation": 1})
        request = {"id": request_digest({"call_id": call["call_id"], "cancel_id": cancel_id}),
                   "method": "cancel_call", "params": {"intent": intent, "cancel_id": cancel_id}}
        with journal.claim(request, {"mode": "action", "revision": "batch-cancel-v1"}) as entry:
            saved = entry.snapshot()
            if saved["terminal"] is not None:
                return saved["terminal"]["value"]
            # Query the original identity only. Cancellation acknowledgement never
            # changes the physical status without a Backend observation.
            execution = self._observe(intent, call, execution, submit=False)
            if saved["phase"] == "dispatched":
                raise RuntimeError("Original cancellation acknowledgement is unconfirmed; native cancel was not repeated.")
            entry.save_intent({"execution_id": execution["execution_id"], "backend_execution_id": execution["backend_execution_id"]})
            entry.mark_dispatched()
            accepted = False
            if execution["backend_execution_id"] is not None and (
                    execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]):
                reply = self._cancel_native(execution)
                if not isinstance(reply, dict) or type(reply.get("accepted")) is not bool:
                    raise ValueError("Malformed Backend cancellation acknowledgement.")
                accepted = reply["accepted"]
                execution = self._observe(intent, call, execution, submit=False)
            result = {"accepted": accepted, "snapshot": _call_snapshot(call["call_id"], execution, schema)}
            entry.save_result({"outcome": "ok", "value": result})
            if metered:
                self._settle_budget(execution)
            return result

    def _cancel_native(self, execution):
        return self.backend.cancel(execution["backend_execution_id"])


class GuardedCleanupBroker:
    """Only inspect or terminate an original released batch execution.

    The recovery host supplies the original provider binding. Reuse the normal
    broker's intent checks and cancellation journal, without exposing any
    preparation, dispatch, supervision or release path to the SDK.
    """

    _description = BatchExecutionBroker._description
    _authorize = BatchExecutionBroker._authorize
    _saved = BatchExecutionBroker._saved
    _inspect = BatchExecutionBroker._inspect
    _finish_use = BatchExecutionBroker._finish_use
    _cancel = BatchExecutionBroker._cancel

    def __init__(self, store, *, run_id, environment_version, provider_id, deployment, coordinator_id, backend,
                 budget_description=None):
        from ._guarded_batch_adapter import _check_backend

        _check_backend(backend)
        self.run_id = text(run_id, "evaluation_run_id")
        if backend.resource_store.resolve() != Path(store).resolve() or backend.journal.endpoint_identity() is None:
            raise ValueError("Cleanup requires the original simulation store and Docker daemon.")
        BatchExecutionBroker.__init__(self, store, environment_version=environment_version, provider_id=provider_id,
            deployment=deployment, coordinator_id=coordinator_id, backend=backend, budget_description=budget_description)

    def _matches_binding(self, binding):
        # binding(store) would capture new source. _saved compares the complete
        # immutable Environment grant with the actual execution's binding.
        return encode(self.backend.config) == encode(binding["config"])

    def _original(self, intent):
        from ._evaluation_measurements import _execution_use_rows
        from ._guarded_batch_adapter import _FORMAT, _deadline
        from .evaluation_ledger import read_evaluation

        intent, call, journal, binding, native, schema, _, _ = self._authorize(intent)
        if call["evaluation_run_id"] != self.run_id:
            raise ValueError("Cleanup cannot adopt another Evaluation's call.")
        run = read_evaluation(self.store, self.run_id)
        batch = run["resolution"]["batch"]
        description = self._description()
        if (run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None
                or batch["coordinator_id"] != self.coordinator_id or batch["host"]["format"] != _FORMAT
                or encode(batch["host"]) != encode(self.binding["deployment"])
                or batch["host"]["configuration"] != {"run_id": self.run_id, "environment_version": self.environment_version}
                or encode(batch.get("simulation_description", description)) != encode(description)):
            raise ValueError("Cleanup requires this Evaluation's original guarded Adapter and simulation deployment.")
        execution = self._saved(intent, call, journal, binding, native, description)
        links = [{"kind": "evaluation_run", "id": self.run_id}, {"kind": "measurement", "id": call["measurement_id"]},
                 {"kind": "call", "id": call["call_id"]}]
        if (not execution or execution["links"] != links or call["execution_ids_json"] != encode([execution["execution_id"]])
                or not execution["backend_execution_id"] or execution["state"]["uncertainty"]
                or execution["state"]["status"] not in ("running", "succeeded", "failed", "cancelled")):
            raise ValueError("Cleanup requires the original confirmed execution and bidirectional call links.")
        with database(self.store) as db:
            db.execute("BEGIN")
            _request_target(db, call, journal)
            connection = db.execute("SELECT * FROM evaluation_connections WHERE connection_id=?",
                                    (call["connection_id"],)).fetchone()
            uses = _execution_use_rows(db, call["measurement_id"], execution_id=execution["execution_id"]).fetchmany(2)
            if (len(uses) != 1 or connection["evaluation_run_id"] != self.run_id
                    or connection["resolution_json"] != encode(self.binding)
                    or fixed_definition(db, self.environment_version, "Environment")["spec"]["mode"] != "create"):
                raise ValueError("No original use on this private guarded connection.")
        deadline = execution_deadline(self.store, self.run_id, intent["submission_id"], links, journal["journal_id"])
        request = execution["request"]
        baseline = journal["progress"].get("execution_preparations", {}).get("batch:deadline:initial")
        if (not baseline or deadline != _deadline(self.store, self.run_id) or request["implementation"] != self.backend.implementation
                or request["image_id"] != self.backend.config["image_id"] or request["backend_id"] != self.backend.backend_id
                or any(request[k] != self.backend.config[k] for k in ("timeout_seconds", "max_output_bytes"))
                or request["worker_version"] != self.backend.worker_ref or encode(request["input"]) != encode(native)
                or any(key in request for key in ("procedure_channel", "stdin_profile", "deadline", "execution_count_limits"))):
            raise ValueError("Original simulation request, preparation or deadline differs.")
        validate_preparation(execution["prepared"], baseline, deadline)
        self._job(execution)
        return intent, call, binding, execution, schema

    def _job(self, execution):
        from ._docker_execution_host_guard import _verify_target
        from ._native_docker_engine import _CONTAINER_ID

        submission, identity = execution["submission_id"], execution["backend_execution_id"]
        job = self.backend.journal.read(submission)
        original = execution["state"]["native"]
        release = {"submission": submission, "container_id": identity, "backend_id": execution["backend_id"],
                   "request_digest": execution["request_digest"], "deadline": execution["request"]["hard_deadline"],
                   "started_at": original["state"]["StartedAt"]}
        if (not _CONTAINER_ID.fullmatch(identity) or not job or job["phase"] != "start_intent"
                or job["name"] != self.backend._name(submission)
                or job["container_id"] != identity or self.backend.journal.find(identity) != submission
                or job["status"]["uncertainty"] or job["status"]["backend_execution_id"] != identity
                or job.get("host_release_intent") != release or encode(job["request"]) != encode(execution["request"])
                or not job["native"] or job["native"]["Created"] != original["created_at"]
                or job["native"]["State"]["StartedAt"] != release["started_at"]
                or self.backend.journal.endpoint_identity() is None):
            raise ValueError("Original simulation job or host release is missing or changed.")
        if _verify_target(job["native"], job):
            if (job["status"]["status"] != "running" or execution["state"]["status"] != "running"
                    or job["native"]["State"]["Pid"] != original["state"]["Pid"]):
                raise ValueError("Original simulation process changed.")
        elif (job["status"]["status"] not in ("succeeded", "failed", "cancelled")
                or not hard_terminal({**execution, "state": job["status"]})
                or (execution["state"]["status"] in _TERMINAL and execution["state"] != job["status"])):
            raise ValueError("Missing native simulation stop evidence.")
        return job

    def _observe(self, intent, call, execution, *, submit):
        from ._docker_execution_host_guard import _verify_target

        if submit:
            raise ValueError("Cleanup cannot submit work.")
        job = self._job(execution)
        identity, submission = job["container_id"], execution["submission_id"]
        self.backend._connect()
        _verify_target(self.backend._inspect(identity, execution["request"]), job)
        state = self.backend.inspect(submission, identity)
        terminal = state["status"] in _TERMINAL
        observed = self.backend.journal.read(submission)
        if (not observed or state["uncertainty"] or state.get("backend_execution_id") != identity
                or state != observed["status"] or observed["host_release_intent"] != job["host_release_intent"]
                or _verify_target(observed["native"], job) != (state["status"] == "running")
                or (terminal and not hard_terminal({**execution, "state": state}))):
            raise ValueError("Original simulation observation is unconfirmed.")
        result = self.backend.results(identity) if terminal else None
        execution = update_execution(self.store, execution["execution_id"], state=state, result=result)
        self._finish_use(call, execution)
        return execution

    def _cancel_native(self, execution):
        from ._docker_execution_host_guard import _handoff, _verify_target

        submission, deadline = execution["submission_id"], execution["request"]["hard_deadline"]
        require_window(deadline)
        with self.backend.journal.lock(submission):
            job = self._job(execution)
            if job["cancel_requested"] or job["status"]["status"] != "running":
                return {"accepted": False}
            offer = {k: v for k, v in job["host_release_intent"].items() if k != "started_at"}
            _handoff(self.backend, offer)
            self.backend._connect()

            def authorize(current):
                # Native inspection and stop share the authenticated socket.
                if not _verify_target(current, job):
                    return False
                require_window(deadline)
                job["cancel_requested"] = True
                self.backend.journal.save(submission, job, evidence=offer, kind="cancel_intent")
                require_window(deadline)
                return True

            status = self.backend._engine_reader._stop_verified(job["container_id"], authorize=authorize)
            return {"accepted": status == 204}

    def inspect(self, intent):
        intent, call, _, execution, schema = self._original(intent)
        return self._inspect(intent, call, execution, schema)

    def cancel(self, intent, cancel_id):
        intent, call, binding, execution, schema = self._original(intent)
        if cancel_id != "terminate:" + call["system_id"] + ":" + call["call_id"]:
            raise ValueError("Only the original system termination cancellation is permitted.")
        if execution["state"]["status"] == "running":
            require_window(execution["request"]["hard_deadline"])
        return self._cancel(intent, call, binding, execution, schema, cancel_id)


def _call_snapshot(call_id, execution, schema):
    state, acquired = execution["state"], execution["result"]
    if state["status"] in _TERMINAL and not hard_terminal(execution):
        raise ValueError("The original guarded execution has no confirmed physical stop.")
    status = "accepted" if state["status"] == "queued" else state["status"]
    result = {"call_id": call_id, "status": status, "uncertainty": state["uncertainty"],
              "uncertain_about": ["execution", "effects"] if state["uncertainty"] else [],
              "result_status": "pending"}
    if status in ("failed", "cancelled", "rejected"):
        result["result_status"] = "unavailable"
        result["error"] = {"code": "backend_error", "message": "Batch execution ended with status " + status + ".",
                           "details": {"execution_id": execution["execution_id"]}}
    elif status == "succeeded":
        result["result_status"] = acquired["status"]
        if acquired["status"] == "available":
            try:
                raw = _raw_result(acquired["value"], _MAX_OUTPUT)
                if raw["exit_code"] != 0 or raw["stdout_truncated"] or raw["timed_out"] or raw["cancelled"] or raw["launch_error"]:
                    raise ValueError("Native batch output does not confirm successful complete output.")
                value = decode_json(raw["stdout"].encode("utf-8"), max_bytes=_MAX_OUTPUT)
                issues = _value_issues(value, schema, "batch operation result")
                if issues:
                    raise ValueError("Batch output does not match the operation result_schema.")
                result["result"] = value
            except (ValueError, TypeError, UnicodeError) as error:
                result["result_status"] = "incomplete"
                result["error"] = {"code": "protocol_error", "message": str(error),
                                   "details": {"execution_id": execution["execution_id"]}}
    _snapshot(result)
    return result
