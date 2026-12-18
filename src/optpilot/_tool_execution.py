"""Permission-bound execution of fixed RuntimeSettings tools.

This broker trusts only providers selected by the runner's concrete isolation
resolver. Schema declarations alone do not qualify an arbitrary provider. The
first runtime supports procedure/Generator JSON tools and no cumulative or
wall-time limits; actual usage is still retained and attributed. Empty-scope
reservations keep final metering observable after the service reply is sent.
"""

from __future__ import annotations

import json
from pathlib import Path

from ._content_identity import request_digest
from ._evaluation_budget_reservations import (
    BudgetAdmissionRejected, find_budget_reservation, reject_budget_preparation, reserve_execution_budget,
    settle_execution_budget, stage_budget_submission,
)
from ._evaluation_computations import read_computation
from ._evaluation_executions import (
    _description, _prepared, _state, _usage, _value, prepare_execution, read_execution, record_preparation, update_execution,
)
from ._evaluation_requests import _read_request, lookup_request
from ._evaluation_store import IdentityConflict, fixed_definition, get_actor, get_run, json_copy
from ._evaluation_usage_allocations import attribute_usage
from ._experiment_store import database, encode, transaction
from .definition_resources import freeze_file, verify_resource
from .sdk.journal import RequestJournal
from .sdk.protocol import error_result


FORMAT = "optpilot.tools.v1"
_KEY = "tool_execution"
_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
PARAMS_SCHEMA = {"type": "object", "additionalProperties": False,
    "required": ["backend", "tool", "arguments"], "properties": {
        "backend": {"type": "string", "minLength": 1}, "tool": {"type": "string", "minLength": 1}, "arguments": {}}}


class ToolRequestRejected(ValueError):
    """Authenticated request cannot select a tool in the frozen namespace."""


def make_tool_resolution(store, providers):
    """Freeze already qualified concrete providers before Evaluation admission."""
    if not isinstance(providers, dict) or any(not isinstance(alias, str) or not alias for alias in providers):
        raise ValueError("Tool providers must be keyed by fixed RuntimeSettings aliases.")
    backends = {}
    for alias, provider in sorted(providers.items()):
        description = json_copy(provider.describe())
        _description(description)
        if any(not callable(getattr(provider, name, None)) for name in (
                "prepare_tool", "submit", "inspect", "results", "submission_result", "cancel", "cancel_submission", "final_usage")):
            raise ValueError("Tool provider lacks durable execution/result/final-metering methods.")
        backends[alias] = {"binding": json_copy(provider.binding(store)), "description": description}
    return {"format": FORMAT, "implementation": freeze_file(store, Path(__file__)), "backends": backends}


class ToolExecutionBroker:
    def __init__(self, store, run_id, providers, resolution):
        self.store, self.run_id = store, run_id
        self.providers, self.resolution = dict(providers), json_copy(resolution)
        if (set(self.resolution) != {"format", "implementation", "backends"}
                or self.resolution["format"] != FORMAT
                or encode(make_tool_resolution(store, self.providers)) != encode(self.resolution)):
            raise ValueError("Tool broker or provider differs from its fixed resolution.")
        with database(store) as db:
            run = get_run(db, run_id)
            if run["admitted_at"] is not None and json.loads(run["resolution_json"]).get("tools") != self.resolution:
                raise ValueError("Tool providers were not fixed before Evaluation admission.")
            runtime = json.loads(run["runtime_json"])
            for alias, fixed in self.resolution["backends"].items():
                if runtime["backends"].get(alias) != fixed["binding"]:
                    raise ValueError("Tool backend differs from RuntimeSettings.")
            evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
            if any(limit["meter"] != "trial_count" for limit in evaluation["budget"]["limits"]):
                raise ValueError("This tool runtime supports empty/trial_count budgets only.")
            previous = db.execute("""SELECT 1 FROM evaluation_requests WHERE evaluation_run_id=?
                AND json_type(progress_json,'$.tool_execution') IS NOT NULL LIMIT 1""", (run_id,)).fetchone()
        directory = Path(store) / ".tool-executions" / request_digest(run_id).replace(":", "_")
        path = directory / "requests.sqlite3"
        if previous is not None and (not path.exists() or not (directory / "cancellations.sqlite3").exists()):
            raise ValueError("Tool dispatch history is missing; original effects cannot be redispatched.")
        self.journal = RequestJournal(path, provider_id="tool-broker:" + request_digest(run_id),
            binding={"run_id": run_id, "resolution": self.resolution})
        self.cancellations = RequestJournal(directory / "cancellations.sqlite3",
            provider_id="tool-cancellation:" + request_digest(run_id), binding={"run_id": run_id, "resolution": self.resolution})

    def _scope(self, journal_id):
        with database(self.store) as db:
            db.execute("BEGIN")
            journal = _read_request(db, journal_id)
            run = get_run(db, self.run_id)
            actor = get_actor(db, journal["actor_run_id"])
            if (run["admitted_at"] is None or journal["evaluation_run_id"] != self.run_id or actor["evaluation_run_id"] != self.run_id
                    or journal["channel"] != "service" or journal["scope_id"] != actor["run_id"]
                    or journal["method"] != "use_tool"
                    or any(journal[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))
                    or json.loads(run["resolution_json"]).get("tools") != self.resolution):
                raise ValueError("Tool execution requires its authenticated original service journal.")
            if actor["role"] == "generator":
                from ._generator_services import _generator_service_authorized
                _generator_service_authorized(db, journal)
            elif actor["role"] == "procedure":
                from .procedure_services import FORMAT as PROCEDURE_FORMAT, ProcedureServiceGateway
                gateway = ProcedureServiceGateway(self.store, self.run_id, {}, None)
                _, _, evaluation, resolved = gateway._scope(db, actor["run_id"])
                marker = journal["progress"].get("procedure_service", {})
                if (marker.get("format") != PROCEDURE_FORMAT or marker.get("contract_digest") != request_digest(resolved)
                        or marker.get("handler_dispatched") is not True or marker.get("dispatched_at") is None
                        or marker.get("permissions_computation_id") is None or "use_tool" not in resolved["services"]
                        or resolved["services"]["use_tool"].get("binding") != {"tools": self.resolution}):
                    raise ValueError("Tool service lacks its original procedure permission/dispatch receipt.")
                proof = read_computation(self.store, marker["permissions_computation_id"])
                access = {"principal": {"role": "procedure", "run_id": actor["run_id"]},
                          "service": "use_tool", "arguments": journal["params"]}
                if (proof["purpose"] != "permissions" or proof["cause_journal_id"] != journal_id
                        or proof["cause_key"] != "service:" + journal_id + ":permissions"
                        or proof["owner_version"] != run["evaluation_version"] or proof["function_pointer"] != "/spec/permissions"
                        or proof["evaluation_run_id"] != self.run_id or proof["input"] != access
                        or proof["finished_at"] is None or proof["error"] is not None or proof.get("output") is not True
                        or proof["resolution"].get("function") != evaluation["permissions"]
                        or proof["resolution"].get("grants") != []
                        or any(proof["resolution"].get(key) != resolved["permissions"][key]
                               for key in ("backend_binding", "backend_description"))):
                    raise ValueError("Tool service permission is not the exact successful AccessRequest proof.")
            else:
                raise ValueError("Candidate/background tools require their own supported information boundary.")
            try:
                _value(journal["params"], PARAMS_SCHEMA, "Tool service arguments")
            except ValueError as error:
                raise ToolRequestRejected(str(error)) from error
            alias = journal["params"]["backend"]
            fixed = self.resolution["backends"].get(alias)
            if fixed is None or alias not in self.providers:
                raise ToolRequestRejected("Tool backend is outside this Evaluation's fixed tools.")
            verify_resource(db, self.resolution["implementation"])
            if json.loads(run["runtime_json"])["backends"].get(alias) != fixed["binding"]:
                raise ValueError("Tool backend is outside RuntimeSettings.")
            tool = fixed["description"]["tools"].get(journal["params"]["tool"])
            if tool is None:
                raise ToolRequestRejected("Unknown tool in the selected fixed backend.")
            try:
                _value(journal["params"]["arguments"], tool["arguments_schema"], "Tool arguments")
            except ValueError as error:
                raise ToolRequestRejected(str(error)) from error
            active = (actor["activity_ended_at"] is None and run["activity_ended_at"] is None and run["sealed_at"] is None
                      and get_actor(db, run["procedure_run_id"])["activity_ended_at"] is None)
        provider = self.providers[alias]
        if (encode(provider.binding(self.store)) != encode(fixed["binding"])
                or encode(provider.describe()) != encode(fixed["description"])):
            raise ValueError("Tool backend identity or contract changed after admission.")
        return journal, dict(actor), fixed, provider, tool, active

    def _marker(self, journal, *, execution_id=None, settled=None):
        marker = {"resolution_digest": request_digest(self.resolution), "request_digest": journal["content_digest"],
                  "submission_id": "tool:" + journal["journal_id"], "reservation_id": "tool-budget:" + journal["journal_id"],
                  "execution_id": execution_id, "settled": False if settled is None else settled}
        with database(self.store) as db, transaction(db):
            current = _read_request(db, journal["journal_id"])
            previous = current["progress"].get(_KEY)
            if previous is not None:
                if (not isinstance(previous, dict) or set(previous) != set(marker) or type(previous["settled"]) is not bool
                        or any(previous.get(key) != marker[key] for key in ("resolution_digest", "request_digest", "submission_id", "reservation_id"))):
                    raise IdentityConflict("Tool service execution marker differs from its fixed request.")
                if previous["execution_id"] not in (None, execution_id) and execution_id is not None:
                    raise IdentityConflict("Tool service already names another execution.")
                marker["execution_id"] = execution_id or previous["execution_id"]
                marker["settled"] = previous["settled"] if settled is None else settled
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode({**current["progress"], _KEY: marker}), journal["journal_id"]))
        return marker

    def _preparation(self, journal, provider, key, limits):
        saved = lookup_request(self.store, journal["journal_id"])["progress"].get("execution_preparations", {}).get(key)
        if saved is not None:
            return saved
        params = journal["params"]
        try:
            prepared = json_copy(provider.prepare_tool(params["tool"], params["arguments"], limits))
            _prepared(prepared)
            if prepared["ready"]:
                description = self.resolution["backends"][params["backend"]]["description"]
                _value(prepared["request"], description["request_schema"],
                       "Native tool request")
                if any(meter not in description["meters"] and meter != "wall_time_seconds" for meter in prepared["estimates"]):
                    raise ValueError("Tool preparation estimates contain an unregistered meter.")
        except (ValueError, TypeError, KeyError):
            prepared = {"ready": False, "issues": ["Tool preparation did not satisfy the fixed contract."],
                        "versions": [], "estimates": {}}
        record_preparation(self.store, journal["journal_id"], step_key=key, prepared=prepared)
        return prepared

    def _execution(self, journal, actor, fixed, provider, marker):
        submission = marker["submission_id"]
        with database(self.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                             (fixed["description"]["backend_id"], submission)).fetchone()
        if row is not None:
            execution = read_execution(self.store, row[0])
        else:
            execution = None
        native = {key: journal["params"][key] for key in ("tool", "arguments")}
        hold = find_budget_reservation(self.store, fixed["description"]["backend_id"], submission)
        if hold is None:
            first = self._preparation(journal, provider, "tool:initial", [])
            if not first["ready"]:
                return None, error_result("rejected", "tool_not_ready", "The fixed tool could not be prepared.")
            try:
                hold = reserve_execution_budget(self.store, self.run_id, reservation_id=marker["reservation_id"],
                    submission_id=submission, backend_description=fixed["description"], input=native, prepared=first,
                    participants=[] if actor["participant"] is None else [actor["participant"]])
            except BudgetAdmissionRejected:
                return None, error_result("rejected", "tool_budget_rejected", "The tool could not pass budget admission.")
        if hold["closed_at"] is not None and hold["execution_id"] is None:
            return None, error_result("rejected", "tool_not_ready", "The original tool preparation was refused.")
        second = self._preparation(journal, provider, "tool:limited", hold["plan"]["applied_limits"])
        if second["ready"] and second["versions"] != hold["input"]["prepared"]["versions"]:
            second = {"ready": False, "issues": ["Tool versions changed between preparation stages."],
                      "estimates": second["estimates"], "versions": second["versions"]}
        if not second["ready"]:
            reject_budget_preparation(self.store, hold["reservation_id"], prepared=second)
            return None, error_result("rejected", "tool_not_ready", "The original tool preparation was refused.")
        links = [{"kind": "evaluation_run", "id": self.run_id}, {"kind": "program_run", "id": actor["run_id"]}]
        expected = prepare_execution(self.store, submission_id=submission, backend_binding=fixed["binding"],
            backend_description=fixed["description"], input=native, prepared=second, links=links,
            cause_journal_id=journal["journal_id"])
        if execution is not None and execution["execution_id"] != expected["execution_id"]:
            raise IdentityConflict("Tool service execution changed.")
        stage_budget_submission(self.store, hold["reservation_id"], execution_id=expected["execution_id"],
                                applied_limits=hold["plan"]["applied_limits"])
        self._marker(journal, execution_id=expected["execution_id"])
        return expected, None

    def _record(self, execution, state, provider):
        state = json_copy(state)
        if state.get("uncertainty") and state.get("status") != execution["state"]["status"]:
            state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
        execution = update_execution(self.store, execution["execution_id"], state=state)
        acquired = provider.submission_result(execution["submission_id"])
        return update_execution(self.store, execution["execution_id"], result=acquired)

    def _settle(self, journal, actor, provider, execution, *, unsubmitted=False):
        for cost in execution["result"]["usage"]:
            if cost["meter"] not in ("wall_time_seconds", "trial_count"):
                attribute_usage(self.store, self.run_id, cost["cost_id"], execution_id=execution["execution_id"],
                    participants=[] if actor["participant"] is None else [actor["participant"]])
        hold = find_budget_reservation(self.store, execution["backend_id"], execution["submission_id"])
        if hold["closed_at"] is not None:
            self._marker(journal, execution_id=execution["execution_id"], settled=True)
            return True
        if execution["state"]["status"] not in _TERMINAL or execution["state"]["uncertainty"]:
            return False
        final = [] if unsubmitted else provider.final_usage(execution["submission_id"], execution["backend_execution_id"])
        if final is None:
            return False
        if not isinstance(final, list):
            raise ValueError("Final tool usage must be a complete list or unknown.")
        for cost in final:
            _usage(cost)
        if not unsubmitted:
            # Acquiring final metering may itself have completed a previously
            # incomplete native result read. Retain that stable value too.
            execution = update_execution(self.store, execution["execution_id"],
                                         result=provider.submission_result(execution["submission_id"]))
        by_id = {item["cost_id"]: item for item in final}
        if len(by_id) != len(final) or any(by_id.get(item["cost_id"]) != item for item in execution["result"]["usage"]):
            raise IdentityConflict("Final tool usage changed an already confirmed cost.")
        execution = update_execution(self.store, execution["execution_id"], result={**execution["result"], "usage": final})
        for cost in execution["result"]["usage"]:
            if cost["meter"] not in ("wall_time_seconds", "trial_count"):
                attribute_usage(self.store, self.run_id, cost["cost_id"], execution_id=execution["execution_id"],
                    participants=[] if actor["participant"] is None else [actor["participant"]])
        if hold["closed_at"] is None:
            reserved_meters = {scope["meter"] for scope in hold["plan"]["scopes"]}
            final_cost_ids = [cost_id for cost_id, cost in by_id.items() if cost["meter"] in reserved_meters]
            settle_execution_budget(self.store, hold["reservation_id"], final_cost_ids=final_cost_ids, metering_evidence={
                "complete": True, "execution_id": execution["execution_id"],
                "method": "not_dispatched" if unsubmitted else "final_usage", "cost_ids": sorted(by_id)})
        self._marker(journal, execution_id=execution["execution_id"], settled=True)
        return True

    def _cancel(self, execution, provider):
        if execution["state"]["status"] in _TERMINAL:
            return
        # The cancellation journal binds the original submission, even when an
        # earlier crash left the native ID unknown. The concrete provider can
        # tombstone a proven unsubmitted request without starting its tool.
        with self.cancellations.claim({"id": execution["execution_id"], "method": "cancel_submission",
                "params": {"submission_id": execution["submission_id"], "request_digest": execution["request_digest"]}},
                {"mode": "action", "revision": "v1"}) as entry:
            saved = entry.snapshot()
            intent = {"execution_id": execution["execution_id"]}
            if saved["intent"] is not None and saved["intent"] != intent:
                raise IdentityConflict("Tool cancellation intent differs from its original execution.")
            if saved["phase"] == "terminal":
                return
            if saved["phase"] == "dispatched":
                # A crash can occur before cancel_submission reaches even the
                # provider's journal. Check a lost acknowledgement first, then
                # resume that same idempotent cancellation if it is unresolved.
                try:
                    observed = json_copy(provider.inspect(execution["submission_id"], execution["backend_execution_id"]))
                except (ValueError, OSError, TimeoutError):
                    observed = None
                if observed is not None:
                    _state(observed)
                    if observed["status"] in _TERMINAL and not observed["uncertainty"]:
                        entry.save_result({"outcome": "ok", "value": observed})
                        return
                # Unknown inspection never supplies another target or request.
                # The concrete provider revalidates the original request and
                # durably tombstones work it has not admitted before returning.
            else:
                entry.save_intent(intent)
                entry.mark_dispatched()
            reply = json_copy(provider.cancel_submission(execution["submission_id"], execution["request"]))
            _state(reply)
            if reply["status"] in _TERMINAL and not reply["uncertainty"]:
                entry.save_result({"outcome": "ok", "value": reply})
            else:
                entry.save_result(error_result("unconfirmed", "tool_cancellation_pending",
                    "Cancellation of the original tool execution requires reconciliation."))

    def _business(self, execution, tool, *, settled=False):
        state, result = execution["state"], execution["result"]
        if state["uncertainty"] or state["status"] not in _TERMINAL or result["status"] == "pending":
            return error_result("unconfirmed", "tool_pending", "The original tool execution requires reconciliation.")
        if state["status"] == "succeeded" and result["status"] in ("incomplete", "unavailable") and not settled:
            return error_result("unconfirmed", "tool_result_pending", "The original tool result acquisition is incomplete.")
        if state["status"] == "succeeded" and result["status"] == "available":
            try:
                _value(result["value"], tool["result_schema"], "Tool business result")
            except ValueError:
                return error_result("failed", "tool_result_invalid", "The tool result does not satisfy its fixed contract.")
            return {"outcome": "ok", "value": result["value"]}
        return error_result("failed", "tool_failed", "The original tool did not produce a complete successful business value.")

    def execute(self, journal_id):
        """Reconcile one authenticated service; never replace an uncertain effect."""
        try:
            journal, actor, fixed, provider, tool, active = self._scope(journal_id)
        except ToolRequestRejected:
            journal = lookup_request(self.store, journal_id)
            if journal["progress"].get(_KEY) is not None:
                raise ValueError("A previously admitted tool request no longer matches its fixed namespace.") from None
            return error_result("rejected", "invalid_tool", "The requested tool or arguments are outside the fixed contract.")
        if journal["progress"].get(_KEY) is not None and self.journal.read(journal_id) is None:
            raise ValueError("Original tool dispatch authority is missing; effects cannot be redispatched.")
        request = {"id": journal_id, "method": "use_tool", "params": {"request_digest": journal["content_digest"]}}
        contract = {"mode": "action", "revision": FORMAT, "resolution_digest": request_digest(self.resolution)}
        with self.journal.claim(request, contract) as entry:
            saved = entry.snapshot()
            marker = self._marker(journal)
            if saved["terminal"] is not None and marker["settled"]:
                return saved["terminal"]
            if (saved["terminal"] is not None and saved["terminal"]["outcome"] == "rejected"
                    and saved["intent"] is None and marker["execution_id"] is None):
                # Admission already refused this identity. A crash before
                # updating the Core marker must not reopen that decision.
                self._marker(journal, settled=True)
                return saved["terminal"]
            try:
                if saved["phase"] not in ("dispatched", "terminal") and not active:
                    with database(self.store) as db:
                        row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                                         (fixed["description"]["backend_id"], marker["submission_id"])).fetchone()
                    if row is None:
                        hold = find_budget_reservation(self.store, fixed["description"]["backend_id"], marker["submission_id"])
                        if hold is not None and hold["closed_at"] is None:
                            reject_budget_preparation(self.store, hold["reservation_id"], prepared={"ready": False,
                                "issues": ["Actor activity ended before tool dispatch."], "estimates": {},
                                "versions": hold["input"]["prepared"]["versions"]})
                    else:
                        execution, _ = self._execution(journal, actor, fixed, provider, marker)
                        execution = update_execution(self.store, execution["execution_id"],
                            state={"status": "rejected", "uncertainty": False, "native": {"not_dispatched": True}},
                            result={"status": "unavailable", "usage": [], "issues": ["Actor activity ended before dispatch."]})
                        self._settle(journal, actor, provider, execution, unsubmitted=True)
                    result = error_result("rejected", "activity_ended", "New tool work cannot start after actor activity ends.")
                    entry.save_result(result)
                    self._marker(journal, settled=True)
                    return result
                execution, rejected = self._execution(journal, actor, fixed, provider, marker)
                if rejected is not None:
                    entry.save_result(rejected)
                    self._marker(journal, settled=True)
                    return rejected
                expected_intent = {"execution_id": execution["execution_id"], "request_digest": execution["request_digest"]}
                if saved["intent"] is not None and saved["intent"] != expected_intent:
                    raise IdentityConflict("Tool private intent differs from its original Core execution.")
                if marker["settled"]:
                    result = self._business(execution, tool, settled=True)
                    if result["outcome"] != "unconfirmed":
                        entry.save_result(result)
                    return result
                if saved["phase"] not in ("dispatched", "terminal"):
                    # Recheck authority after potentially slow pure preparation.
                    if not self._scope(journal_id)[-1]:
                        return error_result("unconfirmed", "tool_cleanup_pending", "Tool preparation awaits inactive-actor cleanup.")
                    entry.save_intent(expected_intent)
                    entry.mark_dispatched()
                    execution = self._record(execution, provider.submit(execution["submission_id"], execution["request"]), provider)
                elif not marker["settled"]:
                    if active and execution["state"]["status"] in ("submitted", "accepted"):
                        # Qualified concrete providers resume their SAME durable
                        # intent. Their native phase machine never reissues an
                        # uncertain create/start or selects a new identity.
                        state = provider.submit(execution["submission_id"], execution["request"])
                    else:
                        if not active:
                            self._cancel(execution, provider)
                        state = provider.inspect(execution["submission_id"], execution["backend_execution_id"])
                    execution = self._record(execution, state, provider)
                if not self._scope(journal_id)[-1] and execution["state"]["status"] not in _TERMINAL:
                    self._cancel(execution, provider)
                    execution = self._record(execution, provider.inspect(execution["submission_id"], execution["backend_execution_id"]), provider)
                settled = self._settle(journal, actor, provider, execution)
                execution = read_execution(self.store, execution["execution_id"])
                if saved["terminal"] is not None:
                    return saved["terminal"]
                result = self._business(execution, tool, settled=settled)
                if result["outcome"] != "unconfirmed":
                    entry.save_result(result)
                return result
            except (OSError, TimeoutError):
                return error_result("unconfirmed", "tool_pending", "The original tool execution requires reconciliation.")
            except (ValueError, TypeError, KeyError):
                if entry.snapshot()["phase"] in ("dispatched", "terminal"):
                    return error_result("unconfirmed", "tool_evidence_invalid", "Original tool evidence requires reconciliation.")
                raise

    def pending(self):
        """Return original service IDs whose execution or final usage needs work."""
        with database(self.store) as db:
            return [row[0] for row in db.execute("""SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id=?
                AND json_type(progress_json,'$.tool_execution')='object'
                AND json_extract(progress_json,'$.tool_execution.settled')=0 ORDER BY rowid""", (self.run_id,))]

    def tick(self):
        """Finish/cancel admitted tools even after their caller or service ends."""
        for journal_id in self.pending():
            self.execute(journal_id)
