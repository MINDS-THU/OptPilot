"""Generator service dispatch, bound to the actor authenticated by its transport."""

from ._content_identity import request_digest
from ._definition_semantics import _business_resources, iter_resource_references
from ._evaluation_requests import _read_request
from ._evaluation_trials import (
    _active, _permission_scope, _procedure_active, _proof, _saved_identity, _save_result,
    accept_trial_service_request, admit_trial_service_permission, admit_trial_submission,
)
from ._evaluation_store import IdentityConflict, fixed_definition
from ._experiment_store import database, encode, transaction
from ._procedure_contract import text
from .candidate_runtime import GuardianRequestUnconfirmed
from .definition_resources import verify_resource
from .function_runtime import FunctionRuntimeUnavailable, run_computation
from .sdk.protocol import error_result


_GENERATOR_EXECUTION_PROGRESS = "generator_execution"
_TRIAL_RESULT_METHODS = ("submit_trial", "get_trial", "poll_trials")


def _generator_service_authorized(db, journal, *, mutable=False):
    """Revalidate an original receipt and the successful fixed FunctionRef."""
    actor, run, _, resolution, _, receipt = _permission_scope(db, journal["actor_run_id"], journal["journal_id"])
    proof = _proof(db, journal, resolution, receipt, actor)
    if proof["finished_at"] is None or proof.get("output") is not True or proof["error"] is not None:
        raise ValueError("Generator service permission is not confirmed.")
    if mutable and (not _active(actor, run) or not _procedure_active(db, run)):
        raise ValueError("Generator or Evaluation no longer accepts changes.")
    return actor, run


def _feedback_refs(method, result):
    if method not in _TRIAL_RESULT_METHODS or result.get("outcome") != "ok":
        return []
    snapshots = result["value"] if method == "poll_trials" else [result["value"]]
    if not isinstance(snapshots, list):
        return []
    refs = []
    for trial in snapshots:
        if (isinstance(trial, dict) and trial.get("status") in ("succeeded", "failed", "cancelled", "unsupported")
                and trial.get("uncertainty") is False and "feedback" in trial):
            refs.extend(ref for _, ref in _business_resources(trial["feedback"], ()))
    return refs


def _feedback_delivery_matches(journal, marker):
    if (type(marker) is not dict or set(marker) != {"receipt", "request_digest", "reply_digest"}
            or marker["request_digest"] != journal["content_digest"]):
        return False
    receipt = marker["receipt"]
    if (type(receipt) is not dict or set(receipt) != {"message_id", "sequence", "phase"}
            or receipt["phase"] != "sent" or type(receipt["sequence"]) is not int or receipt["sequence"] <= 1
            or receipt["message_id"] != f"generator-reply:{receipt['sequence'] - 1}"):
        return False
    envelope = {"message_id": receipt["message_id"], "sequence": receipt["sequence"],
                "payload": {"id": journal["request_id"], **journal["terminal"]}}
    return marker["reply_digest"] == request_digest(envelope)


def _record_feedback_delivery(store, actor_id, frame, envelope, receipt):
    """Bind a confirmed pipe write to the exact authenticated feedback snapshot."""
    request = frame["payload"]
    if (receipt["sequence"] != frame["sequence"] + 1
            or envelope["payload"]["id"] != request["id"]):
        raise ValueError("Feedback delivery does not identify its original request frame.")
    with database(store) as db, transaction(db):
        row = db.execute("""SELECT journal_id FROM evaluation_requests
            WHERE channel='service' AND scope_id=? AND request_id=?""", (actor_id, request["id"])).fetchone()
        if row is None:
            raise ValueError("Delivered feedback has no original Generator request.")
        journal = _read_request(db, row["journal_id"])
        if (journal["actor_run_id"] != actor_id or journal["method"] != request["method"]
                or journal["params"] != request["params"] or journal["terminal"] is None
                or encode(envelope["payload"]) != encode({"id": request["id"], **journal["terminal"]})):
            raise ValueError("Delivered feedback differs from the original Generator request result.")
        _generator_service_authorized(db, journal)
        marker = {"receipt": receipt, "request_digest": journal["content_digest"], "reply_digest": request_digest(envelope)}
        if not _feedback_delivery_matches(journal, marker):
            raise ValueError("Feedback delivery was not confirmed for the original reply.")
        progress = journal["progress"]
        if _GENERATOR_EXECUTION_PROGRESS not in progress:
            progress[_GENERATOR_EXECUTION_PROGRESS] = {"feedback_delivery": marker}
            db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?",
                       (encode(progress), journal["journal_id"]))


def _read_granted(db, actor, ref):
    generator = fixed_definition(db, actor["definition_version"], "CandidateGenerator")
    if any(item == ref for _, item in iter_resource_references(generator)):
        return True
    for row in db.execute("""SELECT journal_id FROM evaluation_requests WHERE channel='service' AND actor_run_id=?
        AND method='save_artifact' AND json_extract(terminal_json,'$.outcome')='ok'
        AND json_extract(terminal_json,'$.value.ref')=?""", (actor["run_id"], ref["ref"])):
        original = _read_request(db, row["journal_id"])
        if original["terminal"]["value"] == ref:
            _generator_service_authorized(db, original)
            return True
    for row in db.execute("""SELECT journal_id FROM evaluation_requests
        WHERE channel='service' AND scope_id=? AND actor_run_id=? AND evaluation_run_id=?
          AND method IN ('submit_trial','get_trial','poll_trials') AND json_extract(terminal_json,'$.outcome')='ok'
          AND json_type(progress_json,'$.generator_execution.feedback_delivery')='object'""",
        (actor["run_id"], actor["run_id"], actor["evaluation_run_id"]),
    ):
        original = _read_request(db, row["journal_id"])
        if ref in _feedback_refs(original["method"], original["terminal"]):
            _generator_service_authorized(db, original)
            if _feedback_delivery_matches(original, original["progress"][_GENERATOR_EXECUTION_PROGRESS]["feedback_delivery"]):
                return True
    return False


def _owned_trial(db, actor, run, submission_id):
    trial = db.execute("""SELECT * FROM evaluation_trial_submissions
        WHERE submission_id=? AND evaluation_run_id=? AND actor_run_id=? AND participant=?""",
        (submission_id, run["id"], actor["run_id"], actor["participant"]),
    ).fetchone()
    if trial is None:
        raise ValueError("Unknown trial submission.")
    _saved_identity(db, trial)
    return trial


def _trial_service(store, journal):
    from ._evaluation_trials import _current_result

    method, params = journal["method"], journal["params"]
    with database(store) as db, transaction(db):
        original = _read_request(db, journal["journal_id"])
        if original["terminal"] is not None:
            return original["terminal"]
        actor, run = _generator_service_authorized(db, original, mutable=(method == "cancel_trial"))
        if method == "poll_trials":
            value = [_current_result(db, _owned_trial(db, actor, run, identity))
                     for identity in params["submission_ids"]]
        else:
            trial = _owned_trial(db, actor, run, params["submission_id"])
            result = _current_result(db, trial)
            if method == "get_trial":
                value = result
            elif result["cancel_requested"]:
                value = {"accepted": True, "reason": "Cancellation was already requested."}
            elif result["status"] not in ("accepted", "running") or db.execute(
                "SELECT 1 FROM evaluation_trial_completions WHERE submission_id=?", (trial["submission_id"],),
            ).fetchone():
                value = {"accepted": False, "reason": "Trial completion is already recorded."}
            else:
                result["cancel_requested"] = True
                db.execute("UPDATE evaluation_trial_submissions SET current_result_json=? WHERE submission_id=?",
                           (encode(result), trial["submission_id"]))
                value = {"accepted": True, "reason": "Cancellation requested."}
        return _save_result(db, original, {"outcome": "ok", "value": value})


class GeneratorTrialGateway:
    def __init__(self, store, run_id, *, permission_backend, artifact_capture=None, artifact_stage=None, tool_broker=None):
        self.store, self.run_id, self.permission_backend = store, run_id, permission_backend
        self.artifact_capture = artifact_capture
        self.artifact_stage = artifact_stage
        self.tool_broker = tool_broker

    def _save_artifact(self, journal_id):
        with database(self.store) as db:
            db.execute("BEGIN")
            journal = _read_request(db, journal_id)
            if journal["terminal"] is not None:
                return journal["terminal"]
            _generator_service_authorized(db, journal, mutable=True)
        if self.artifact_capture is None:
            receipt = {"error": "artifact_unsupported"}
        else:
            try:
                receipt = self.artifact_capture(journal["actor_run_id"], request_id=journal["request_id"],
                                               journal_id=journal_id, path=journal["params"]["path"])
            except (GuardianRequestUnconfirmed, OSError, TimeoutError):
                return self._result(journal_id, error_result("unconfirmed", "artifact_pending",
                    "The original workspace capture is unconfirmed."))
        if type(receipt) is not dict:
            raise ValueError("Invalid Generator workspace capture receipt.")
        with database(self.store) as db, transaction(db):
            current = _read_request(db, journal_id)
            if current["terminal"] is not None:
                return current["terminal"]
            _generator_service_authorized(db, current, mutable=True)
            if set(receipt) == {"ref"}:
                resource = receipt["ref"]
                verify_resource(db, resource)
                result = {"outcome": "ok", "value": resource}
            elif receipt == {"error": "artifact_unsupported"}:
                result = error_result("unsupported", "artifact_unsupported", "This Generator provider cannot save artifacts.")
            elif receipt == {"error": "artifact_limit"}:
                result = error_result("rejected", "artifact_limit", "The workspace capture exceeded its size or entry limit.")
            elif receipt == {"error": "artifact_unavailable"}:
                result = error_result("rejected", "artifact_unavailable", "The requested workspace path could not be captured.")
            else:
                raise ValueError("Invalid Generator workspace capture receipt.")
            return _save_result(db, current, result)

    def _read_artifact(self, journal_id):
        def unavailable():
            return error_result("rejected", "artifact_unavailable", "The requested artifact is unavailable.")

        with database(self.store) as db, transaction(db):
            journal = _read_request(db, journal_id)
            if journal["terminal"] is not None:
                return journal["terminal"]
            actor, _ = _generator_service_authorized(db, journal, mutable=True)
            ref = journal["params"]["ref"]
            if not _read_granted(db, actor, ref):
                return _save_result(db, journal, unavailable())
        if self.artifact_stage is None:
            receipt = {"error": "artifact_unsupported"}
        else:
            try:
                receipt = self.artifact_stage(journal["actor_run_id"], request_id=journal["request_id"],
                                              journal_id=journal_id, ref=ref)
            except (GuardianRequestUnconfirmed, OSError, TimeoutError):
                return self._result(journal_id, error_result("unconfirmed", "artifact_pending",
                    "The original artifact mapping is unconfirmed."))
        with database(self.store) as db, transaction(db):
            current = _read_request(db, journal_id)
            if current["terminal"] is not None:
                return current["terminal"]
            _generator_service_authorized(db, current, mutable=True)
            if type(receipt) is dict and set(receipt) == {"path"}:
                result = {"outcome": "ok", "value": {"path": text(receipt["path"], "artifact path")}}
            elif receipt == {"error": "artifact_unsupported"}:
                result = error_result("unsupported", "artifact_unsupported", "This Generator provider cannot map artifacts.")
            elif receipt == {"error": "artifact_limit"}:
                result = error_result("rejected", "artifact_limit", "The workspace has reached its artifact limit.")
            elif receipt == {"error": "artifact_unavailable"}:
                result = unavailable()
            else:
                raise ValueError("Invalid Generator artifact mapping receipt.")
            return _save_result(db, current, result)

    def _result(self, journal_id, result):
        with database(self.store) as db, transaction(db):
            return _save_result(db, _read_request(db, journal_id), result)

    def dispatch(self, actor_run_id, request):
        with database(self.store) as db:
            owner = db.execute("SELECT evaluation_run_id FROM evaluation_actors WHERE run_id=?",
                               (actor_run_id,)).fetchone()
            if owner is None or owner["evaluation_run_id"] != self.run_id:
                raise ValueError("Generator belongs to another Evaluation.")
        try:
            journal = accept_trial_service_request(self.store, actor_run_id, request)
        except IdentityConflict:
            return error_result("rejected", "identity_conflict", "Request identity has different content.")
        if journal["terminal"] is not None:
            return journal["terminal"]
        identity = journal["journal_id"]
        try:
            proof = admit_trial_service_permission(self.store, actor_run_id, identity,
                                                   permission_backend=self.permission_backend)
        except FunctionRuntimeUnavailable:
            return self._result(identity, error_result("unconfirmed", "permissions_pending", "Permissions are pending."))
        if proof is None:
            with database(self.store) as db:
                return _read_request(db, identity)["terminal"]
        proof = run_computation(self.store, proof["computation_id"], backend=self.permission_backend)
        if proof["finished_at"] is None:
            return self._result(identity, error_result("unconfirmed", "permissions_pending", "Permissions are pending."))
        if proof.get("output") is not True or proof["error"] is not None:
            return self._result(identity, error_result("rejected", "permission_denied", "Permission was denied or failed."))
        method = journal["method"]
        try:
            if method == "submit_trial":
                return admit_trial_submission(self.store, actor_run_id, identity)
            if method in ("publish_candidate", "finish"):
                from ._evaluation_candidate_selection import finish_generator, publish_candidate

                handler = publish_candidate if method == "publish_candidate" else finish_generator
                value = handler(self.store, identity)
                with database(self.store) as db:
                    terminal = _read_request(db, identity)["terminal"]
                return terminal if terminal is not None else self._result(identity, {"outcome": "ok", "value": value})
            if method == "save_artifact":
                return self._save_artifact(identity)
            if method == "read_artifact":
                return self._read_artifact(identity)
            if method == "use_tool":
                if self.tool_broker is None:
                    return self._result(identity, error_result("unsupported", "tools_unsupported",
                        "This Evaluation has no configured tool provider."))
                # Unknown effects remain retryable even if a provider response
                # is lost. Reconciliation also runs independently of this RPC.
                try:
                    result = self.tool_broker.execute(identity)
                except Exception:
                    result = error_result("unconfirmed", "tool_pending", "The original tool request is unconfirmed.")
                return self._result(identity, result)
            return _trial_service(self.store, journal)
        except (IdentityConflict, ValueError):
            return self._result(identity, error_result("rejected", "generator_request_rejected",
                "The request does not satisfy this Generator's scope or current state."))
