"""Trusted execution and transport for an Evaluation's isolated Generator programs."""

from collections.abc import Mapping
import json

from ._candidate_execution import _TERMINAL
from ._content_identity import request_digest
from ._evaluation_executions import prepare_execution, read_execution, record_preparation, update_execution
from ._evaluation_requests import _read_request, validate_method_result
from ._evaluation_store import finite_time, fixed_definition, get_actor, get_run, json_copy
from ._experiment_store import database, encode, transaction
from ._generator_services import _GENERATOR_EXECUTION_PROGRESS, _feedback_refs, _record_feedback_delivery
from ._procedure_contract import text
from .candidate_runtime import GuardianRequestUnconfirmed, freeze_generator_sdk
from .definition_resources import freeze_file
from .evaluation_ledger import read_actor, read_evaluation, record_actor_state
from .procedure_services import FORMAT as PROCEDURE_FORMAT, _lock
from .sdk.candidate_protocol import encode_json, validate_program_transport
from .sdk.protocol import error_result


_FORMAT = "optpilot.generator.execution.v1"
_PROGRESS_KEY = _GENERATOR_EXECUTION_PROGRESS
_PAGE_SIZE = 50


class GeneratorStartRejected(ValueError):
    """The requested participant cannot be started under this Evaluation."""


class GeneratorStartUnavailable(ValueError):
    """The frozen Generator provider did not pass startup preparation."""


class GeneratorExecutionManager:
    """Drive stable native executions and authenticated service requests.

    The injected handler accepts (actor_run_id, request) and returns a
    replay-safe MethodResult. Delivery retries reuse the original private
    envelope; repeated service IDs in separate requests reach the handler.
    """

    def __init__(self, store, evaluation_run_id, *, backend, handler):
        self.store = store
        self.run_id = text(evaluation_run_id, "evaluation_run_id")
        self.backend = backend
        self.handler = handler
        read_evaluation(store, self.run_id)
        self.implementation = freeze_file(store, __file__)

    def _cause(self, db, journal_id, params):
        run = get_run(db, self.run_id)
        journal = _read_request(db, journal_id)
        receipt = journal["progress"].get("procedure_service")
        contract = json.loads(run["resolution_json"]).get("procedure_services")
        if (run["admitted_at"] is None or journal["channel"] != "service" or journal["method"] != "start_generator"
                or journal["evaluation_run_id"] != self.run_id or journal["actor_run_id"] != run["procedure_run_id"]
                or journal["scope_id"] != run["procedure_run_id"] or journal["params"] != params
                or any(journal[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))
                or not isinstance(contract, dict) or "start_generator" not in contract.get("services", {})
                or not isinstance(receipt, dict) or receipt.get("format") != PROCEDURE_FORMAT
                or receipt.get("handler_dispatched") is not True
                or not receipt.get("permissions_computation_id")
                or receipt.get("contract_digest") != request_digest(contract)
                or journal["accepted_at"] > finite_time(receipt.get("dispatched_at", -1))):
            raise ValueError("Generator startup requires the original authorized procedure dispatch.")
        return run, journal

    def _declared(self, db, run, participant):
        evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
        version = evaluation["participants"].get(participant)
        if version is None:
            raise GeneratorStartRejected("Unknown Evaluation participant.")
        definition = fixed_definition(db, version, ("CandidateGenerator", "Candidate"))
        if definition["kind"] != "CandidateGenerator":
            raise GeneratorStartRejected("The Evaluation participant is not a CandidateGenerator.")
        runtime = json.loads(run["runtime_json"])
        key = runtime["participants"].get(participant, {}).get("generator")
        binding = runtime["backends"].get(key)
        if binding is None:
            raise GeneratorStartRejected("The Generator participant has no fixed runtime backend.")
        declared = {"definition_version": version, "backend_key": key, "backend_binding": binding,
                    "program": definition["spec"]["program"], "options": definition["spec"]["options"],
                    "instances": evaluation["trials"].get(participant, {}).get("instances", [])}
        interaction = json.loads(run["resolution_json"]).get("interaction", {})
        if "generator_providers" in interaction:
            provider = interaction["generator_providers"].get(key)
            if not isinstance(provider, dict) or set(provider) != {"binding", "description"} or provider["binding"] != binding:
                raise GeneratorStartRejected("Generator provider differs from the fixed Evaluation admission.")
            declared["backend_description"] = provider["description"]
        return declared

    def _provider(self, selected, *, startup=False):
        key = selected["backend_key"]
        backend = self.backend.get(key) if isinstance(self.backend, Mapping) else self.backend
        if backend is None or encode(backend.binding(self.store)) != encode(selected["backend_binding"]):
            if startup:
                raise GeneratorStartRejected("Generator provider differs from the fixed RuntimeSettings binding.")
            raise ValueError("The original Generator provider binding is unavailable.")
        if not startup and encode(backend.describe()) != encode(selected["backend_description"]):
            raise ValueError("Generator provider description differs from the original execution.")
        return backend

    @staticmethod
    def _id(journal_id):
        return "generator:" + journal_id

    @staticmethod
    def _input(resolution, actor_id):
        return {
            "program": resolution["program"], "sdk": resolution["sdk"], "resources": [],
            "start": {"message_id": "program-started:" + actor_id, "sequence": 1, "payload": {
                "type": "program_started", "program_run_id": actor_id, "role": "generator",
                "options": resolution["options"], "instances": resolution["instances"],
            }},
        }

    @staticmethod
    def _bounds(resolution):
        config = resolution["backend_binding"]["config"]
        if type(config) is not dict:
            raise ValueError("Generator provider requires fixed channel bounds.")
        maximum_bytes, maximum_messages = config.get("max_line_bytes"), config.get("max_messages")
        if (type(maximum_bytes) is not int or not 256 <= maximum_bytes <= 1048576
                or type(maximum_messages) is not int or not 1 <= maximum_messages <= 100000):
            raise ValueError("Generator provider requires fixed channel bounds.")
        return maximum_bytes, maximum_messages

    def _preflight(self, declared, actor_id, journal_id):
        backend = self._provider(declared, startup=True)
        binding = declared["backend_binding"]
        description = json_copy(backend.open(binding["config"], binding["credentials"]))
        if (encode(description) != encode(backend.describe())
                or encode(description) != encode(declared.get("backend_description", description))):
            raise GeneratorStartRejected("Generator Backend description differs from the fixed deployment.")
        resolution = {"format": _FORMAT, "implementation": self.implementation, **declared,
                      "backend_description": description, "sdk": freeze_generator_sdk(self.store),
                      "service_journal_id": journal_id}
        self._bounds(resolution)
        prepared = backend.prepare(self._input(resolution, actor_id), [])
        record_preparation(self.store, journal_id, step_key="generator-ready:" + request_digest(prepared), prepared=prepared)
        if not prepared["ready"]:
            raise GeneratorStartUnavailable("Generator startup preparation did not pass: " + encode(prepared["issues"]))
        return {**resolution, "prepared": prepared}

    def start_generator(self, journal_id, params):
        """Admit the authorized Generator and return its queryable actor identity."""
        params = json_copy(params)
        if type(params) is not dict or set(params) != {"participant"} or type(params["participant"]) is not str:
            raise GeneratorStartRejected("start_generator requires one participant name.")
        participant = params["participant"]
        actor_id = self._id(text(journal_id, "journal_id"))
        with _lock(self.store, self.run_id, actor_id, _PROGRESS_KEY):
            with database(self.store) as db:
                db.execute("BEGIN")
                run, journal = self._cause(db, journal_id, params)
                exists = db.execute("SELECT 1 FROM evaluation_actors WHERE run_id=?", (actor_id,)).fetchone()
                if exists is None:
                    self._require_start(db, run, journal)
                    declared = self._declared(db, run, participant)
            if exists is None:
                resolution = self._preflight(declared, actor_id, journal_id)
                with database(self.store) as db, transaction(db):
                    run, journal = self._cause(db, journal_id, params)
                    self._require_start(db, run, journal)
                    db.execute("""INSERT INTO evaluation_actors
                        (run_id,evaluation_run_id,role,managed,participant,definition_version,
                         definition_pointer,options_json,resolution_json,admitted_at)
                        VALUES (?,?,'generator',0,?,?,'/spec/program',?,?,?)""",
                        (actor_id, self.run_id, participant, declared["definition_version"],
                         encode(declared["options"]), encode(resolution), finite_time()))
            actor, resolution = self._actor(actor_id)
            self._project(actor, self._execution(actor, resolution))
        return actor_id

    @staticmethod
    def _require_start(db, run, journal):
        procedure = get_actor(db, run["procedure_run_id"])
        if (run["activity_ended_at"] is not None or run["sealed_at"] is not None
                or procedure["activity_ended_at"] is not None
                or journal["terminal"] is not None):
            raise GeneratorStartRejected("The procedure cannot admit a new Generator after activity ends.")

    def _actor(self, actor_id):
        actor = read_actor(self.store, actor_id)
        if (actor["evaluation_run_id"] != self.run_id or actor["role"] != "generator" or actor["managed"]
                or actor["definition_pointer"] != "/spec/program"
                or any(actor[key] is not None for key in ("binding", "candidate_run_id", "measurement_id", "prepare_index"))):
            raise ValueError("Generator execution requires this Evaluation's admitted Generator actor.")
        resolution = actor["resolution"]
        if resolution.get("format") != _FORMAT or resolution.get("implementation") != self.implementation:
            raise ValueError("Generator has a different frozen execution implementation.")
        with database(self.store) as db:
            db.execute("BEGIN")
            run, journal = self._cause(db, resolution["service_journal_id"], {"participant": actor["participant"]})
            declared = self._declared(db, run, actor["participant"])
        if (self._id(journal["journal_id"]) != actor_id or journal["accepted_at"] > actor["admitted_at"]
                or actor["definition_version"] != declared["definition_version"] or actor["options"] != declared["options"]
                or any(encode(resolution.get(key)) != encode(value) for key, value in declared.items())):
            raise ValueError("Generator actor differs from its original startup request.")
        return actor, resolution

    def _execution(self, actor, resolution, *, prepare_if_missing=True):
        actor_id = actor["run_id"]
        submission = "generator-program:" + actor_id
        links = [{"kind": "evaluation_run", "id": self.run_id}, {"kind": "program_run", "id": actor_id}]
        saved = {"input": self._input(resolution, actor_id), "cause_journal_id": resolution["service_journal_id"],
                 **{key: resolution[key] for key in ("prepared", "backend_binding", "backend_description")}}
        with database(self.store) as db:
            row = db.execute("SELECT execution_id FROM evaluation_executions WHERE backend_id=? AND submission_id=?",
                             (saved["backend_description"]["backend_id"], submission)).fetchone()
        if row is None:
            if not prepare_if_missing:
                raise ValueError("Generator has no original native execution.")
            return prepare_execution(self.store, submission_id=submission, links=links, **saved)
        execution = read_execution(self.store, row[0])
        if any(encode(execution[key]) != encode(value) for key, value in saved.items()) or execution["links"] != links:
            raise ValueError("Generator execution differs from its frozen actor.")
        return execution

    def _artifact_backend(self, actor_id):
        actor, resolution = self._actor(actor_id)
        execution = self._execution(actor, resolution, prepare_if_missing=False)
        return self._provider(resolution), execution["submission_id"]

    def save_artifact(self, actor_id, *, request_id, journal_id, path):
        backend, submission = self._artifact_backend(actor_id)
        capture = getattr(backend, "save_generator_artifact", None)
        if not callable(capture):
            return {"error": "artifact_unsupported"}
        return capture(submission, request_id=request_id, journal_id=journal_id, path=path)

    def read_artifact(self, actor_id, *, request_id, journal_id, ref):
        backend, submission = self._artifact_backend(actor_id)
        stage = getattr(backend, "read_generator_artifact", None)
        if not callable(stage):
            return {"error": "artifact_unsupported"}
        return stage(submission, request_id=request_id, journal_id=journal_id, ref=ref)

    def _progress(self, resolution, *, update=None):
        journal_id = resolution["service_journal_id"]
        with database(self.store) as db, transaction(db):
            journal = _read_request(db, journal_id)
            progress = journal["progress"]
            state = progress.get(_PROGRESS_KEY, {"processed": 0, "pending_reply": None, "stop_requested": False, "drained": False})
            if update is not None:
                state = {**state, **update}
                progress[_PROGRESS_KEY] = state
                db.execute("UPDATE evaluation_requests SET progress_json=? WHERE journal_id=?", (encode(progress), journal_id))
            return state

    def _page(self, backend, execution, resolution, after):
        maximum_bytes, maximum_messages = self._bounds(resolution)
        if type(after) is not int or not 0 <= after <= maximum_messages:
            raise ValueError("Saved Generator output cursor is outside its fixed bounds.")
        limit = min(_PAGE_SIZE, maximum_messages - after + 1)
        page = backend.poll_output(execution["submission_id"], after_sequence=after, limit=limit)
        if type(page) is not list or len(page) > min(limit, maximum_messages - after):
            raise ValueError("Generator output page exceeds its fixed bounds.")
        frames = []
        for sequence, item in enumerate(page, after + 1):
            item = validate_program_transport(item, direction="inbound", wire="generator", max_bytes=maximum_bytes)
            if item["sequence"] != sequence or item["message_id"] != f"generator-request:{sequence}":
                raise ValueError("Generator output does not extend its original sequence.")
            frames.append(item)
        return frames

    def _reply(self, resolution, actor_id, frame):
        request = frame["payload"]
        result = validate_method_result(self.handler(actor_id, request))
        sequence = frame["sequence"]
        envelope = {"message_id": f"generator-reply:{sequence}", "sequence": sequence + 1,
                    "payload": {"id": request["id"], **result}}
        maximum, _ = self._bounds(resolution)
        try:
            encode_json(envelope, max_bytes=maximum - 1)
        except ValueError:
            envelope["payload"] = {"id": request["id"], **error_result("unconfirmed", "reply_too_large", "Reply exceeds channel bound.")}
        validate_program_transport(envelope, direction="outbound", wire="generator", max_bytes=maximum - 1)
        return envelope

    def _send(self, backend, execution, resolution, actor_id, frame, envelope):
        receipt = backend.deliver_input(execution["submission_id"], envelope)
        if (type(receipt) is not dict or set(receipt) != {"message_id", "sequence", "phase"}
                or receipt["message_id"] != envelope["message_id"] or type(receipt["sequence"]) is not int
                or receipt["sequence"] != envelope["sequence"]
                or receipt["phase"] not in ("queued", "sending", "sent")):
            raise ValueError("Generator provider did not confirm the original delivery intent.")
        if _feedback_refs(frame["payload"]["method"], envelope["payload"]):
            # A queued frame does not authorize artifact reads. Retry the same
            # frame until the guardian confirms the complete pipe write.
            if receipt["phase"] != "sent":
                return False
            _record_feedback_delivery(self.store, actor_id, frame, envelope, receipt)
        self._progress(resolution, update={"processed": frame["sequence"], "pending_reply": None})
        return True

    def _exchange(self, actor, resolution, execution, backend, progress):
        page = self._page(backend, execution, resolution, progress["processed"])
        pending = progress["pending_reply"]
        if pending is not None and not page:
            raise ValueError("The original Generator request for a pending reply is missing.")
        for frame in page:
            sequence = frame["sequence"]
            if pending is None:
                envelope = self._reply(resolution, actor["run_id"], frame)
                self._progress(resolution, update={"pending_reply": {"request_digest": request_digest(frame), "envelope": envelope}})
            else:
                if pending["request_digest"] != request_digest(frame):
                    raise ValueError("Pending Generator reply differs from its original request.")
                maximum, _ = self._bounds(resolution)
                envelope = validate_program_transport(pending["envelope"], direction="outbound", wire="generator",
                                                      max_bytes=maximum - 1)
                if (envelope["sequence"] != sequence + 1 or envelope["message_id"] != f"generator-reply:{sequence}"
                        or envelope["payload"]["id"] != frame["payload"]["id"]):
                    raise ValueError("Pending Generator reply has a different request identity.")
            if not self._send(backend, execution, resolution, actor["run_id"], frame, envelope):
                return
            pending = None

    def _retry_services(self, actor_id):
        # An unconfirmed snapshot may outlive the child. The gateway reconciles
        # the same journal and applies current authority to any fresh effect.
        with database(self.store) as db:
            requests = [_read_request(db, row[0]) for row in db.execute("""SELECT journal_id FROM evaluation_requests
                WHERE channel='service' AND actor_run_id=? AND scope_id=? AND terminal_json IS NULL
                ORDER BY rowid LIMIT ?""", (actor_id, actor_id, _PAGE_SIZE))]
        for entry in requests:
            self.handler(actor_id, {"id": entry["request_id"], "method": entry["method"], "params": entry["params"]})

    def _project(self, actor, execution):
        actor_id = actor["run_id"]
        state = execution["state"]
        current = read_actor(self.store, actor_id)
        return record_actor_state(self.store, actor_id, {
            "status": state["status"], "uncertainty": state["uncertainty"], "execution_ids": [execution["execution_id"]],
            "candidates": current["finished_candidates"],
        })["state"]

    def _observe(self, execution, state):
        from ._evaluation_wall_time import observe_wall_time_program_end

        if state["uncertainty"] and state["status"] != execution["state"]["status"]:
            state = {**state, "status": execution["state"]["status"], "native": {"observation": state}}
        execution = update_execution(self.store, execution["execution_id"], state=state)
        observe_wall_time_program_end(self.store, self.run_id, execution)
        return execution

    def _terminal(self, resolution, execution, backend, progress):
        if not progress["drained"]:
            # Preserve provider evidence past the live service window. These
            # frames never earned a Core dispatch while the Generator was active.
            page = self._page(backend, execution, resolution, progress["processed"])
            if page:
                self._progress(resolution, update={"processed": page[-1]["sequence"], "pending_reply": None})
                return execution
            self._progress(resolution, update={"drained": True})
        return update_execution(self.store, execution["execution_id"], result=backend.submission_result(execution["submission_id"]))

    def _drive(self, actor_id, stop=False):
        from ._evaluation_wall_time import observe_wall_time_program_end

        with _lock(self.store, self.run_id, actor_id, _PROGRESS_KEY):
            actor, resolution = self._actor(actor_id)
            execution = self._execution(actor, resolution)
            observe_wall_time_program_end(self.store, self.run_id, execution)
            submission = execution["submission_id"]
            run = read_evaluation(self.store, self.run_id)
            procedure = read_actor(self.store, run["procedure_run_id"])
            stopping = stop or procedure["activity_ended_at"] is not None or run["activity_ended_at"] is not None
            progress = self._progress(resolution, update={"stop_requested": True} if stopping else None)
            terminal = execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]
            if terminal and progress["drained"] and execution["result"]["status"] in ("available", "unavailable"):
                state = self._project(actor, execution)
                self._retry_services(actor_id)
                return state
            backend = self._provider(resolution)
            try:
                if not terminal:
                    if progress["stop_requested"]:
                        observed = backend.cancel_submission(submission, execution["request"])
                    elif execution["state"]["status"] in ("submitted", "accepted", "queued"):
                        # A native identity can exist before the first start.
                        # Only submit can advance the exact saved create/start intent.
                        observed = backend.submit(submission, execution["request"])
                    else:
                        observed = backend.inspect(submission, execution["backend_execution_id"])
                    execution = self._observe(execution, observed)
                    terminal = execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]
                if terminal:
                    self._project(actor, execution)
                    execution = self._terminal(resolution, execution, backend, progress)
                elif (not progress["stop_requested"] and execution["state"]["status"] == "running"
                      and not execution["state"]["uncertainty"]):
                    self._exchange(actor, resolution, execution, backend, progress)
            except (OSError, TimeoutError, GuardianRequestUnconfirmed):
                if not terminal:
                    observed = {**execution["state"], "uncertainty": True, "native": {"generator_channel_unconfirmed": True}}
                    execution = self._observe(execution, observed)
            self._retry_services(actor_id)
            return self._project(actor, execution)

    def _ids(self):
        with database(self.store) as db:
            return [row[0] for row in db.execute("""SELECT run_id FROM evaluation_actors
                WHERE evaluation_run_id=? AND role='generator' ORDER BY rowid""", (self.run_id,))]

    def tick(self):
        """Advance the saved native executions and handle bounded service pages."""
        return [self._drive(actor_id) for actor_id in self._ids()]

    def stop(self):
        """Request cancellation and continue observing each original execution."""
        return [self._drive(actor_id, stop=True) for actor_id in self._ids()]

    def get_program(self, actor_id):
        """Return the saved ProgramState for one Generator in this Evaluation."""
        actor = read_actor(self.store, actor_id)
        if actor["evaluation_run_id"] != self.run_id or actor["role"] != "generator" or actor["managed"]:
            raise ValueError("Generator is outside this Evaluation.")
        if actor["state"] is None:
            raise ValueError("Generator execution state has not been recorded yet.")
        return actor["state"]
