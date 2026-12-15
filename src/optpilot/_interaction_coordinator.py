"""Serial coordinator for persisted requests and isolated Candidate channels.

It reuses batch control/context/measurement mechanics. Callback model state is
owned by the Adapter process; Candidate bytes use a separate isolated provider.
All effect identities and projection inputs are committed before dispatch.
"""

from __future__ import annotations

import json

from ._active_schemas import REFRESHABLE_ADAPTER_ADVANCE_SQL
from ._background_programs import _cause as background_context_cause, _pointer as background_pointer, start_background_programs
from ._batch_coordinator import committed_callback_receipt
from ._batch_measurements import BatchMeasurementCoordinator, BatchSourceUnavailable
from ._candidate_delivery import authorized_program_input
from ._candidate_execution import CandidateExecutionManager
from ._continuous_observations import (
    current_continuous_poll, current_observation_authority, read_continuous_scopes,
    read_next_continuous_observation_input,
)
from ._evaluation_advances import _exact_clock_poll, confirm_callback_advance
from ._evaluation_call_updates import reconcile_call_request
from ._evaluation_calls import (
    _availability, _call_view, _get_call, admit_program_submission, bind_call_arguments, call_decision_definition,
    prepare_call_submission, read_call, reject_unsubmitted_call,
)
from ._evaluation_callback_proofs import deliver_pending_proofs, uses_compact_receipts, verify_provider_head
from ._evaluation_computations import read_computation
from ._evaluation_measurements import finish_measurement, read_measurement, stage_measurement_end
from ._evaluation_program_messages import (
    _can_deliver_program, _has_measurement_started, _measurement_end_reason, append_program_message,
    read_program_messages, record_program_message,
)
from ._evaluation_projections import (
    _FORMAT as PROJECTION_FORMAT, _definition, _delivery, _find, _saved_plan, admit_projection, finish_projection,
    read_feedback_input, read_observation_input,
)
from ._evaluation_records import (
    _callback_collection, _value_issues, read_connection, record_callback_sources, register_callback_message_stream,
)
from ._evaluation_requests import _read_request, lookup_request
from ._evaluation_schedules import (
    _clock_threshold, _system_stop, admit_scheduled_computation, finish_scheduled_computation, read_schedule_state,
    read_schedule_triggers, read_scheduled_input,
)
from ._evaluation_store import IdentityConflict, get_actor, read_json
from ._evaluation_sources import read_function_sources
from ._evaluation_system_requests import (
    ReplyPermissionError, _resolve_reply_handle, auto_assign_system_request,
    current_reply_handle, ingest_system_request, list_system_requests,
)
from ._experiment_store import database
from .evaluation_ledger import read_actor
from .function_runtime import FunctionRuntimeUnavailable, resolve_function_runtime, run_computation


_TERMINAL = {"succeeded", "failed", "cancelled", "rejected"}
_MAX_CACHED_FEEDBACK_RECEIPTS = 65536
_MAX_CACHED_MEASUREMENT_USES = 65536
_MAX_CACHED_SETTLED_OBSERVATIONS = 8192


class InteractionCoordinator(BatchMeasurementCoordinator):
    supports_preparation = True
    def __init__(self, *args, candidates, candidate_services=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.candidates = candidates
        self.candidate_services = candidate_services
        self._sent_messages = set()
        self._outbound_sent_through = {}
        self._inbound_processed_through = {}
        # Cache receipts only after their outbound message exists. Delivery still checks the provider receipt.
        self._recorded_feedback_receipts = set()
        self._completed_feedback_checks = {}
        self._settled_observations = set()
        self._verified_callback_connections = set()
        self._routed_positions = {}
        self._started_measurement_uses = set()
        self._defer_joined_binding = None
        self._deferred_binding = None

    def _repair_callback_sources(self, connection_id):
        # A controller can exit between ingestion and collecting the source page.
        with database(self.store) as db:
            missing = [row[0] for row in db.execute("""SELECT journal_id FROM evaluation_requests
                WHERE channel='adapter' AND method='poll' AND connection_id=?
                AND json_type(progress_json,'$.record_ingestion') IS NOT NULL
                AND json_type(progress_json,'$.callback_sources') IS NULL ORDER BY rowid""", (connection_id,))]
        for identity in missing:
            original = lookup_request(self.store, identity)
            metadata = self.host.source_metadata(connection_id,
                [message["message_id"] for message in original["terminal"]["value"]["messages"]])
            record_callback_sources(self.store, identity, metadata, coordinator_id=self.coordinator_id)

    def acknowledge_poll(self, journal_id, *, compact_callback=False):
        if self.host.deployment.get("format") == "optpilot.callback-adapter-host.v1":
            request = lookup_request(self.store, journal_id)
            self._repair_callback_sources(request["connection_id"])
            if compact_callback:
                deliver_pending_proofs(self.store, self.host, request["connection_id"], coordinator_id=self.coordinator_id)
                return
        self.host.acknowledge(committed_callback_receipt(self.store, journal_id, provider_id=self.host.provider_id,
            deployment=self.host.deployment, coordinator_id=self.coordinator_id))

    def _register_provider_stream(self, connection_id, sender_id):
        if self.host.deployment.get("format") == "optpilot.callback-adapter-host.v1":
            register_callback_message_stream(self.store, connection_id=connection_id, sender_id=sender_id,
                                             coordinator_id=self.coordinator_id)
        else:
            super()._register_provider_stream(connection_id, sender_id)

    def poll(self, connection_id):
        connection = read_connection(self.store, connection_id)
        if connection["evaluation_run_id"] != self.run_id or connection["environment_version"] != self.environment_version:
            raise ValueError("Connection is outside this Evaluation's selected Environment.")
        with database(self.store) as db:
            provider_sender = _callback_collection(db, connection_id)
        if provider_sender is None and connection["disconnected_at"] is None and (
                self.host.deployment.get("format") == "optpilot.callback-adapter-host.v1"):
            metadata = self.host.session_metadata(connection_id)
            if (metadata["system_id"] != connection["system_id"] or metadata["coordinator_id"] != self.coordinator_id
                    or metadata["provider_id"] != self.host.provider_id):
                raise ValueError("Host session metadata differs from its validated SystemSession.")
            provider_sender = metadata["sender_id"]
            self._register_provider_stream(connection_id, provider_sender)
        compact = self.host.deployment.get("format") == "optpilot.callback-adapter-host.v1" and uses_compact_receipts(
            self.store, connection, getattr(self.host, "supports_acknowledge_v2", False) is True,
        )
        if compact:
            if connection_id not in self._verified_callback_connections:
                verify_provider_head(self.store, self.host, connection_id)
                self._verified_callback_connections.add(connection_id)
            self._repair_callback_sources(connection_id)
            deliver_pending_proofs(self.store, self.host, connection_id, coordinator_id=self.coordinator_id)
        boundary = super().poll(connection_id, compact_callback=True) if compact else super().poll(connection_id)
        if boundary is None:
            return None
        # On restart, replay the retained prefix to repair interrupted routing.
        # Advance the process-local cut only after every record was applied.
        start = self._routed_positions.get(connection_id, 0)
        stop = boundary["position"]
        if stop <= start:
            return boundary
        with database(self.store) as db:
            records = [row["record_id"]
                for row in db.execute("""SELECT r.record_id FROM evaluation_message_records r
                    JOIN evaluation_message_streams s ON s.sender_id=r.sender_id
                    WHERE r.system_id=? AND s.environment_version=?
                      AND r.position>? AND r.position<=?
                      AND r.payload_type IN ('operation_requested','request_closed') ORDER BY r.position""",
                    (connection["system_id"], connection["environment_version"], start, stop))]
        for identity in records:
            ingest_system_request(self.store, identity, coordinator_id=self.coordinator_id)
        self._routed_positions[connection_id] = stop
        return boundary

    def reconcile_advance(self, journal_id):
        """Recover the original advance and its committed prefix receipt."""
        request = lookup_request(self.store, journal_id)
        if (request["channel"] != "adapter" or request["method"] != "advance"
                or request["evaluation_run_id"] != self.run_id
                or request["environment_version"] != self.environment_version):
            raise ValueError("Advance belongs to another coordinator.")
        result = self.dispatch(journal_id)
        if result["terminal"] is None:
            self.poll(request["connection_id"])
            result = self.dispatch(journal_id)
        if result["terminal"] is not None and result["terminal"]["outcome"] == "ok":
            confirm_callback_advance(self.store, journal_id, provider_id=self.host.provider_id,
                deployment=self.host.deployment, coordinator_id=self.coordinator_id)
            result = lookup_request(self.store, journal_id)
        return result

    def refresh_advances(self):
        """Settle admitted advances before terminating their created system."""
        with database(self.store) as db:
            journals = [row[0] for row in db.execute(f"""SELECT journal_id FROM evaluation_requests
                WHERE evaluation_run_id=? AND environment_version=? AND {REFRESHABLE_ADAPTER_ADVANCE_SQL}
                ORDER BY rowid""",
                (self.run_id, self.environment_version))]
        settled = True
        for journal_id in journals:
            result = self.reconcile_advance(journal_id)
            terminal = result["terminal"]
            if terminal is None or terminal["outcome"] not in ("ok", "rejected", "unsupported"):
                settled = False
        return settled

    def _binding(self, measurement, assignment, binding, instance, task):
        if binding["kind"] == "value":
            return super()._binding(measurement, assignment, binding, instance, task)
        actor = assignment["actor_run_id"]
        identity = measurement["measurement_id"]
        joined = (actor, identity) in self._started_measurement_uses
        if (joined and self._defer_joined_binding == identity
                and len(measurement["assignments"]) == 1):
            with database(self.store) as db:
                active = _can_deliver_program(db, actor)
                state_json = get_actor(db, actor)["state_json"]
                sole_actor = [row[0] for row in db.execute("""SELECT run_id FROM evaluation_actors
                    WHERE evaluation_run_id=? AND role='candidate' AND managed=0 LIMIT 2""", (self.run_id,))]
            state = json.loads(state_json) if state_json is not None else {}
            if (active and sole_actor == [actor] and state.get("status") == "running"
                    and state.get("uncertainty") is False):
                # This is the last measurement and its only binding. The same
                # actor will be observed freshly before processing any inbound
                # channel messages, with no intervening coordinator effects.
                self._deferred_binding = (actor, measurement)
                return
        execution = self.candidates.ensure(actor)
        if self._candidate_binding_ended(measurement, execution):
            return
        # Cancellation may still be pending after delivery authority is revoked.
        # Keep observing that execution without opening a new interaction.
        with database(self.store) as db:
            if not _can_deliver_program(db, actor):
                return
        if joined:
            return
        context = read_computation(self.store, measurement["context_computation_id"])["output"]
        append_program_message(self.store, actor, "measurement-started:" + identity, {
            "type": "measurement_started", "measurement_id": identity,
            "decisions": binding["decisions"], "context": context})
        self.candidates.measurement_use(actor, identity)
        # Both the immutable envelope and original execution-use interval have
        # committed. A restarted controller reconstructs this cache by replaying
        # those two idempotent writes.
        if len(self._started_measurement_uses) < _MAX_CACHED_MEASUREMENT_USES:
            self._started_measurement_uses.add((actor, identity))

    def _candidate_binding_ended(self, measurement, execution):
        if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]:
            self._fail(measurement, {"reason": "Candidate program ended before its measurement interaction completed.",
                                     "execution_id": execution["execution_id"]})
            return True
        return False

    def tick_measurements_and_channels(self, measurements):
        # Restrict deferred checks to the last measurement's sole Candidate
        # binding. Earlier measurements and standalone calls retain their
        # original ordering, even if their startup was previously committed.
        try:
            for identity in measurements:
                self._defer_joined_binding = identity if identity == measurements[-1] else None
                self.advance(identity, include_execution_use=False)
            self._defer_joined_binding = None
            self.tick_channels()
        finally:
            self._defer_joined_binding = None
            self._deferred_binding = None

    def advance(self, measurement_id, *, include_execution_use=True):
        measurement = super().advance(measurement_id, include_execution_use=include_execution_use)
        if measurement["status"] in ("completed", "failed", "cancelled", "unsupported") and measurement["end"] is not None:
            for assignment in measurement["assignments"]:
                actor = read_actor(self.store, assignment["actor_run_id"])
                if actor["managed"] or actor["role"] != "candidate":
                    continue
                with database(self.store) as db:
                    started = _has_measurement_started(db, actor["run_id"], measurement_id)
                if started:
                    self.candidates.measurement_use(actor["run_id"], measurement_id, finished=True)
        return measurement

    def _advance_background_programs(self, measurement, programs):
        identity = measurement["measurement_id"]
        connection = measurement["connection_id"]
        assignments = [item for item in measurement["assignments"] if item["source_key"].startswith("background:")]
        cut = self.poll(connection)
        if cut is None:
            return False
        context = {"measurement_id": identity, "measurement_start": None, "measurement_end": None,
                   "read_at": cut, "interval": {"start": cut, "end": cut}}

        def source_input(name):
            source = read_function_sources(self.store, identity, slot="background_context", background_program=name,
                context=context, sender_ids=self.senders(connection))
            if source["missing_error"]:
                raise BatchSourceUnavailable(source)
            return source["input"]

        for name, program in programs.items():
            cause = background_context_cause(identity, name)
            try:
                saved = self.function(cause=cause, purpose="background_context",
                    owner=measurement["task_instance_version"], pointer=background_pointer(name) + "/context/project",
                    source_measurement_id=identity, input_factory=lambda name=name: source_input(name))
            except FunctionRuntimeUnavailable as error:
                with database(self.store) as db:
                    pending = db.execute("SELECT 1 FROM evaluation_computations WHERE evaluation_run_id=? AND cause_key=?",
                                         (self.run_id, cause)).fetchone()
                if pending is None:
                    self._fail(measurement, {"reason": str(error), "background_program": name})
                return False
            if saved["finished_at"] is None:
                return False
            issues = [] if saved["error"] is not None else _value_issues(
                saved["output"], program["context"]["schema"], "BackgroundProgram.context output")
            if saved["error"] is not None or issues:
                self._fail(measurement, {"reason": "BackgroundProgram context failed.",
                                         "computation_id": saved["computation_id"], "issues": issues})
                return False
        for assignment in assignments:
            if not self._control(measurement, assignment, True):
                return False
        for assignment in assignments:
            actor_id = assignment["actor_run_id"]
            try:
                execution = self.candidates.ensure(actor_id)
            except (OSError, TimeoutError):
                return False
            if self._background_terminal(execution):
                self._fail(measurement, {"reason": "BackgroundProgram ended before measurement startup.",
                                         "execution_id": execution["execution_id"]})
                return False
            if execution["state"]["status"] != "running" or execution["state"]["uncertainty"]:
                return False
            with database(self.store) as db:
                joined = _has_measurement_started(db, actor_id, identity)
            if not joined:
                self.receive(actor_id)
        if not start_background_programs(self.store, identity, coordinator_id=self.coordinator_id):
            return False
        ready = True
        for assignment in assignments:
            actor_id = assignment["actor_run_id"]
            delivery = (actor_id, "background-started:" + identity)
            previously_sent = delivery in self._sent_messages
            self.deliver(actor_id)
            self.receive(actor_id)
            # Give the program an interaction tick between first delivery
            # and checks that can inspect its setup effects.
            if not previously_sent or delivery not in self._sent_messages:
                ready = False
        return ready

    @staticmethod
    def _background_terminal(execution):
        return execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]

    def _close_background_programs(self, measurement):
        try:
            return self._settle_background_programs(measurement)
        except (OSError, TimeoutError):
            return False

    def _settle_background_programs(self, measurement):
        identity = measurement["measurement_id"]
        closed = True
        for assignment in measurement["assignments"]:
            if not assignment["source_key"].startswith("background:"):
                continue
            actor_id = assignment["actor_run_id"]
            with database(self.store) as db:
                started = _has_measurement_started(db, actor_id, identity)
                calls = [row[0] for row in db.execute("SELECT call_id FROM evaluation_calls WHERE actor_run_id=? ORDER BY rowid",
                                                      (actor_id,))]
            if started:
                for call_id in calls:
                    self.progress_call(call_id)
                if not all(self.feedback(call_id) for call_id in calls):
                    closed = False
                    continue
                notice_id = "background-ended:" + identity
                append_program_message(self.store, actor_id, notice_id,
                                       {"type": "background_ended", "measurement_id": identity})
                actor = read_actor(self.store, actor_id)
                if actor["activity_ended_at"] is None:
                    self.deliver(actor_id)
                    if (actor_id, notice_id) not in self._sent_messages:
                        execution = self.candidates.observe(actor_id)
                        if not self._background_terminal(execution):
                            closed = False
                            continue
            execution = self.candidates.observe(actor_id, cancel=True)
            if not self._background_terminal(execution) or execution["result"]["status"] == "pending":
                closed = False
                continue
            current = read_measurement(self.store, identity)
            if any(use["execution_id"] == execution["execution_id"] and "end" not in use
                   for use in current["execution_use"]):
                self.candidates.measurement_use(actor_id, identity, finished=True)
        return closed

    def _tick_schedules(self, connection_id):
        with database(self.store) as db:
            identities = [row[0] for row in db.execute("""SELECT measurement_id FROM evaluation_measurements
                WHERE connection_id=? AND status='running' ORDER BY rowid""", (connection_id,))]
        for identity in identities:
            measurement = read_measurement(self.store, identity, include_execution_use=False)
            instance, task, _ = self._definitions(measurement)
            self._run_schedules(measurement, task, instance["background"]["checks"], phase="regular")

    def settle_system_clock_stops(self, measurement_ids, boundary):
        """Settle only the Stop work belonging to this exact checkpoint."""
        for identity in measurement_ids:
            measurement = read_measurement(self.store, identity, include_execution_use=False)
            if measurement["status"] not in ("running", "closing"):
                continue
            instance, task, _ = self._definitions(measurement)
            if not self._run_schedules(measurement, task, instance["background"]["checks"],
                    phase="closing" if measurement["status"] == "closing" else "regular",
                    system_stop_boundary=boundary):
                return False
        return True

    def _measurement_boundary(self, measurement, task, boundary):
        if _system_stop(task) is None:
            return boundary
        with database(self.store) as db:
            return _exact_clock_poll(db, measurement["connection_id"], boundary, self.coordinator_id)

    def _finish_after_control(self, measurement, task, boundary, *, checks):
        if measurement["start"] is None:
            return super()._finish_after_control(measurement, task, boundary, checks=checks)
        identity = measurement["measurement_id"]
        if not self._run_schedules(measurement, task, checks, phase="closing"):
            return read_measurement(self.store, identity)
        final_reward = (measurement["context_computation_id"] is not None
                        and task.get("reward", {}).get("schedule", {}).get("at_end", False))
        if final_reward or any(check.get("schedule", {}).get("at_end", False) for check in checks):
            if measurement["end"] is None:
                measurement = stage_measurement_end(self.store, identity, coordinator_id=self.coordinator_id, boundary=boundary)
            if not self._run_schedules(measurement, task, checks, phase="final"):
                return read_measurement(self.store, identity)
            boundary = measurement["end"]
        return finish_measurement(self.store, identity, coordinator_id=self.coordinator_id, boundary=boundary)

    def _run_schedules(self, measurement, task, checks, *, phase, system_stop_boundary=None):
        identity = measurement["measurement_id"]
        context_ready = measurement["context_computation_id"] is not None
        reward = task.get("reward") if context_ready else None
        slots = [("reward", {"decision": item}) for item in reward["recipients"]] if reward else []
        slots += [("condition", {"condition_index": index}) for index, check in enumerate(checks)
                  if "schedule" in check]
        if context_ready and "stop" in task and phase != "final":
            slots.append(("stop", {}))
        if system_stop_boundary is not None:
            slots = [(slot, selector) for slot, selector in slots if slot == "stop" and _system_stop(task) is not None]
        if not slots:
            return True
        senders = self.senders(measurement["connection_id"])
        ready = []
        for slot, selector in slots:
            state = read_schedule_state(self.store, identity, slot=slot, **selector)
            self._send_reward(measurement, state["last"])
            if state["pending"] is not None:
                saved = state["pending"]
                ready.append((saved["proof"]["read_at"], saved, None))
                continue
            if phase == "closing":
                continue
            triggers = read_schedule_triggers(self.store, identity, slot=slot, sender_ids=senders,
                                              coordinator_id=self.coordinator_id, limit=1, **selector)
            if not triggers:
                continue
            plan = read_scheduled_input(self.store, identity, slot=slot, trigger=triggers[0],
                                        sender_ids=senders, coordinator_id=self.coordinator_id, **selector)
            if plan is not None:
                ready.append((plan["proof"]["read_at"], None, plan))
        if not ready:
            return True
        if system_stop_boundary is not None:
            ready = [item for item in ready if all(item[0][key] <= system_stop_boundary[key]
                     for key in ("position", "wall_time", "system_time"))]
        # For a shared cut, preserve Reward recipient order and check
        # conditions before Task.stop can end the measurement.
        ready.sort(key=lambda item: (item[0]["position"], item[0]["wall_time"]))
        for _, saved, plan in ready:
            if saved is None:
                source = plan["source"]
                resolution = error = None
                threshold = plan["proof"]["slot"] == "stop" and _clock_threshold(task["stop"]) is not None
                if not source["missing_error"] and not threshold:
                    try:
                        resolution = resolve_function_runtime(self.store, self.run_id, owner_version=source["owner_version"],
                            function_pointer=source["function_pointer"], input=source["input"], backend=self.function_backend)
                    except FunctionRuntimeUnavailable as unavailable:
                        error = str(unavailable)
                saved = admit_scheduled_computation(self.store, plan, resolution=resolution, resolution_error=error,
                                                   coordinator_id=self.coordinator_id)
            if saved["outcome"] == "pending":
                computation = run_computation(self.store, saved["computation_id"], backend=self.function_backend)
                if computation["finished_at"] is None:
                    return False
                saved = finish_scheduled_computation(self.store, saved["computation_id"], coordinator_id=self.coordinator_id)
            self._send_reward(measurement, saved)
            if phase == "regular" and system_stop_boundary is None:
                # Re-read the next exact trigger before comparing the slots.
                return False
        return True

    def _send_reward(self, measurement, saved):
        if saved is None or saved["outcome"] != "reward":
            return
        proof = saved["proof"]
        for assignment in measurement["assignments"]:
            actor_id = assignment["actor_run_id"]
            actor = read_actor(self.store, actor_id)
            if actor["managed"] or actor["role"] != "candidate" or proof["decision"] not in assignment["granted_scope"]["decisions"]:
                continue
            with database(self.store) as db:
                if not _can_deliver_program(db, actor_id) or not _has_measurement_started(db, actor_id, measurement["measurement_id"]):
                    continue
            reward_id = saved["computation_id"]
            append_program_message(self.store, actor_id, "reward:" + reward_id, {
                "type": "reward", "measurement_id": measurement["measurement_id"], "decision": proof["decision"],
                "reward_id": reward_id, "data": saved["data"], "final": proof["at_end"],
            })

    def end_notices(self, actor_id, *, blocked_measurements=()):
        """End only after already-obtained feedback has settled or failed.

        The measurement's boundary is already fixed. A genuinely later business
        result can still produce feedback for the retained original Candidate.
        """
        with database(self.store) as db:
            if not _can_deliver_program(db, actor_id):
                return
            measurements = [row[0] for row in db.execute("""SELECT m.measurement_id FROM evaluation_measurements m
                JOIN evaluation_control_assignments a USING(measurement_id)
                WHERE a.actor_run_id=? AND m.end_json IS NOT NULL
                    AND m.status IN ('completed','failed','cancelled','unsupported') ORDER BY m.rowid""", (actor_id,))]
        for identity in measurements:
            if identity in blocked_measurements:
                continue
            with database(self.store) as db:
                started = _has_measurement_started(db, actor_id, identity)
            if started:
                measurement = read_measurement(self.store, identity)
                append_program_message(self.store, actor_id, "measurement-ended:" + identity, {
                    "type": "measurement_ended", "measurement_id": identity, "reason": _measurement_end_reason(measurement)})

    def project(self, plan):
        source = plan["source"]
        resolution = None
        with database(self.store) as db:
            existing = _find(db, plan["cause"]["identity"])
        if existing is None and source["function_pointer"] is not None and not source["missing_error"]:
            resolution = resolve_function_runtime(self.store, self.run_id, owner_version=source["owner_version"],
                function_pointer=source["function_pointer"], input=source["input"], backend=self.function_backend)
        projection = admit_projection(self.store, plan, resolution=resolution)
        if projection["computation_id"] is None:
            return True
        computation = run_computation(self.store, projection["computation_id"], backend=self.function_backend)
        if computation["finished_at"] is None:
            return False
        finish_projection(self.store, projection["computation_id"])
        return True

    def route_requests(self, connection_id):
        connection = read_connection(self.store, connection_id)
        if connection["evaluation_run_id"] != self.run_id or connection["environment_version"] != self.environment_version:
            raise ValueError("Cannot route requests from another Evaluation/Environment connection.")
        for request in list_system_requests(self.store, connection_id):
            if request["state"] != "open":
                continue
            if request["target"] is None:
                auto_assign_system_request(self.store, request["system_id"], request["request_id"],
                                           coordinator_id=self.coordinator_id, evaluation_run_id=self.run_id)
            handle = current_reply_handle(self.store, request["system_id"], request["request_id"])
            if handle is None:
                continue
            measurement = read_measurement(self.store, handle["measurement_id"], include_execution_use=False)
            if measurement["evaluation_run_id"] != self.run_id:
                continue
            actor = read_actor(self.store, handle["actor_run_id"])
            if actor["managed"]:
                raise ValueError("PR06 does not support on_request ValueBindings.")
            with database(self.store) as db:
                _, _, _, definition, _ = _definition(db, actor["run_id"], handle["measurement_id"], handle["decision"])
            if definition["observe"].get("delivery", "on_request") == "continuous":
                continue  # The serial scope pump owns both initial and updates.
            try:
                plan = read_observation_input(self.store, actor["run_id"], measurement_id=handle["measurement_id"],
                    decision=handle["decision"], reply_handle=handle["handle"],
                    sender_ids=self.senders(measurement["connection_id"]))
            except ReplyPermissionError:
                continue
            self.project(plan)

    def recover_revoked_observations(self):
        """Settle already admitted work even when its scope is no longer live.

        Historical plans retain their input/attempt identity. Finishing runs the
        current delivery gate, so a revoked scope produces suppression evidence.
        """
        from ._continuous_observations import _settled
        with database(self.store) as db:
            db.execute("BEGIN")
            plans = []
            for (computation_id,) in db.execute("""SELECT computation_id FROM evaluation_computations
                WHERE evaluation_run_id=? AND purpose='decision_observe'
                AND json_extract(CASE WHEN json_valid(cause_key) THEN cause_key ELSE '{}' END,'$.format')=?
                ORDER BY computation_id""", (self.run_id, PROJECTION_FORMAT)):
                if computation_id in self._settled_observations:
                    continue
                row = db.execute("SELECT * FROM evaluation_computations WHERE computation_id=?",
                                 (computation_id,)).fetchone()
                plan = _saved_plan(db, row)
                if _settled(db, plan["cause"]):
                    # Completion, delivery and suppression evidence are durable. A fresh controller
                    # still validates every row because its cache starts empty.
                    if row["finished_at"] is not None and len(self._settled_observations) < _MAX_CACHED_SETTLED_OBSERVATIONS:
                        self._settled_observations.add(computation_id)
                elif not current_observation_authority(db, plan["cause"]):
                    plans.append(plan)
        for plan in plans:
            self.project(plan)

    def continuous_observations(self, connection_id):
        """Advance one head per live scope without draining other channels."""
        scopes = read_continuous_scopes(self.store, self.run_id, connection_id)
        minimum = max((item["minimum_poll_at"] for item in scopes if item["needs_poll"]), default=None)
        poll = None
        if minimum is not None:
            poll = current_continuous_poll(self.store, self.run_id, connection_id, minimum)
            if poll is None:
                self.poll(connection_id)  # At most one extra poll for this round.
                poll = current_continuous_poll(self.store, self.run_id, connection_id, minimum)
        for scope in scopes:
            plan = read_next_continuous_observation_input(self.store, scope["actor_run_id"],
                measurement_id=scope["measurement_id"], decision=scope["decision"],
                reply_handle=scope["reply_handle"], sender_ids=self.senders(connection_id), poll_journal_id=poll)
            if plan is not None:
                self.project(plan)

    def revoke_notices(self, actor_id):
        with database(self.store) as db:
            if not _can_deliver_program(db, actor_id):
                return
            notices = []
            for row in db.execute("""SELECT h.*,r.operation FROM evaluation_reply_handles h
                JOIN evaluation_system_requests r ON r.system_id=h.system_id AND r.request_id=h.request_id
                WHERE h.actor_run_id=? ORDER BY h.issued_at,h.handle""", (actor_id,)):
                if not _has_measurement_started(db, actor_id, row["measurement_id"]):
                    continue
                try:
                    _resolve_reply_handle(db, row["handle"], actor_run_id=actor_id, measurement_id=row["measurement_id"],
                                          decision=row["decision"], operation=row["operation"])
                except ReplyPermissionError:
                    notices.append({"type": "reply_revoked", "measurement_id": row["measurement_id"], "reply_handle": row["handle"]})
        for payload in notices:
            append_program_message(self.store, actor_id, "reply-revoked:" + payload["reply_handle"], payload)

    def deliver(self, actor_id):
        # Skip the contiguous prefix already confirmed by this controller.
        # A pending or unauthorized message may precede a confirmed one.
        confirmed_through = self._outbound_sent_through.get(actor_id, 0)
        cursor = confirmed_through
        while True:
            page = read_program_messages(self.store, actor_id, direction="outbound", after_sequence=cursor)
            if not page:
                return
            for message in page:
                cursor = message["sequence"]
                identity = (actor_id, message["message_id"])
                if identity not in self._sent_messages:
                    envelope = authorized_program_input(self.store, actor_id, message["message_id"])
                    if envelope is None:
                        continue
                    receipt = self.candidates.deliver(actor_id, envelope)
                    if (type(receipt) is not dict or type(receipt.get("sequence")) is not int
                            or receipt != {"message_id": message["message_id"], "sequence": cursor, "phase": "sent"}):
                        if envelope["payload"]["type"] in ("reward", "background_started", "call_feedback"):
                            return  # Keep a later end notice behind earlier delivery.
                        continue
                    self._sent_messages.add(identity)
                if cursor == confirmed_through + 1:
                    confirmed_through = cursor
                    self._outbound_sent_through[actor_id] = cursor

    def interface_error(self, actor_id, message_id, code):
        with database(self.store) as db:
            if not _can_deliver_program(db, actor_id):
                return
        append_program_message(self.store, actor_id, "interface-error:" + message_id, {
            "type": "interface_error", "related_message_id": message_id, "code": code})

    def progress_service(self, actor_id, message_id):
        """Dispatch only the authorized original intent and confirm real replay."""
        if self.candidate_services is None:
            self.interface_error(actor_id, message_id, "unsupported")
            return True
        gateway = self.candidate_services
        try:
            service = gateway.advance(actor_id, message_id)
            if service["terminal"] is not None:
                return True
            if service["adapter_journal_id"] is not None:
                self.dispatch(service["adapter_journal_id"])
                service = gateway.advance(actor_id, message_id)
            if service["terminal"] is not None:
                return True
            if service["resume"] is not None:
                # A new resume requires a new provider delivery attempt. The
                # ordinary deliver receipt proves only its original send.
                for item in gateway.replay_page(service["journal_id"], limit=16):
                    for _ in range(2):
                        envelope = authorized_program_input(self.store, actor_id, item["message_id"])
                        receipt = None if envelope is None else self.candidates.replay(
                            actor_id, envelope, replay_id=item["replay_id"])
                        service = gateway.ack_replay(service["journal_id"], item["sequence"], delivery_receipt=receipt)
                        if service["resume"]["cursor"] >= item["sequence"]:
                            break
                        # A validated queued/sending receipt can be checked
                        # once more without waiting through the whole runner.
                        # Recheck authority and retain the same attempt identity.
                        if receipt is None or receipt["phase"] not in ("queued", "sending"):
                            break
                    if service["resume"]["cursor"] < item["sequence"]:
                        break
            return service["terminal"] is not None
        except IdentityConflict:
            self.interface_error(actor_id, message_id, "identity_conflict")
            return False
        except (OSError, TimeoutError):
            # Both providers retain their original intent. A failed transport
            # observation is neither a new submission nor a sent receipt.
            return False

    def refresh_candidate_services(self):
        """Reconcile admitted services before closing their Adapter connection."""
        if self.candidate_services is None:
            return True
        with database(self.store) as db:
            pending = [(row["actor_run_id"], row["message_id"]) for row in db.execute("""SELECT actor_run_id,
                json_extract(progress_json,'$.candidate_service.inbound_message_id') AS message_id
                FROM evaluation_requests WHERE evaluation_run_id=? AND channel='candidate_service'
                AND terminal_json IS NULL ORDER BY rowid""", (self.run_id,))]
        settled = True
        for actor_id, message_id in pending:
            if message_id is None:
                raise ValueError("Candidate service lacks its original authenticated request.")
            if not self.progress_service(actor_id, message_id):
                settled = False
        return settled

    def receive(self, actor_id, *, acquire=True):
        actor = read_actor(self.store, actor_id)
        if acquire:
            with database(self.store) as db:
                cursor = db.execute("SELECT COALESCE(MAX(sequence),0) FROM evaluation_program_messages WHERE actor_run_id=? AND direction='inbound'",
                                    (actor_id,)).fetchone()[0]
            for envelope in self.candidates.receive(actor_id, after_sequence=cursor):
                record_program_message(self.store, actor_id, "inbound", envelope)
        # A restarted controller reprocesses all retained frames. In this
        # controller, a pending frame keeps its place even if later work finishes.
        processed_through = self._inbound_processed_through.get(actor_id, 0)
        cursor = processed_through
        while True:
            page = read_program_messages(self.store, actor_id, direction="inbound", after_sequence=cursor)
            if not page:
                return
            for message in page:
                cursor = message["sequence"]
                payload = message["envelope"]["payload"]
                if payload["type"] == "submit_value":
                    try:
                        call = admit_program_submission(self.store, actor_id, message["message_id"], coordinator_id=self.coordinator_id)
                    except IdentityConflict:
                        self.interface_error(actor_id, message["message_id"], "identity_conflict")
                        continue
                    except ValueError:
                        self.interface_error(actor_id, message["message_id"], "forbidden")
                        continue
                    with database(self.store) as db:
                        retained = _can_deliver_program(db, actor_id)
                        joined = _has_measurement_started(db, actor_id, call["measurement_id"])
                    if retained and joined:
                        append_program_message(self.store, actor_id, "submission-received:" + call["call_id"], {
                            "type": "submission_received", "measurement_id": call["measurement_id"],
                            "submission_id": call["submission_id"], "call_id": call["call_id"]})
                    elif retained:
                        self.interface_error(actor_id, message["message_id"], "forbidden")
                    self.progress_call(call["call_id"])
                    # A joined actor now has its durable receipt. An actor that
                    # has yet to join may need one later, even for a rejected call.
                    # Keep unsettled calls on the original inbound retry path.
                    finished = (joined or not retained) and call["state"]["status"] in _TERMINAL
                elif actor["role"] == "background":
                    self.interface_error(actor_id, message["message_id"], "unsupported")
                    finished = True
                else:
                    finished = self.progress_service(actor_id, message["message_id"])
                if finished and cursor == processed_through + 1:
                    processed_through = cursor
                    self._inbound_processed_through[actor_id] = cursor

    def progress_call(self, call_id):
        call = read_call(self.store, call_id)
        if call["state"]["status"] in _TERMINAL:
            return
        if call["adapter_journal_id"] is None:
            with database(self.store) as db:
                unavailable = _availability(db, _get_call(db, call_id))
            if unavailable is not None:
                # Pending control alone cannot justify a fabricated terminal
                # result. The ledger checks for a definite closure/revocation.
                try:
                    reject_unsubmitted_call(self.store, call_id, coordinator_id=self.coordinator_id)
                except ValueError:
                    pass
                return
        measurement = read_measurement(self.store, call["measurement_id"], include_execution_use=False)
        submission = call["submission"]
        instance, decision, owner, pointer, request = call_decision_definition(self.store, call_id)
        if call["arguments_blob"] is None:
            computation_id = None
            if "map" in decision:
                mapped = self.function(cause="call:" + call_id + ":map", purpose="call_map", owner=owner,
                    pointer=pointer + "/map", input_factory=lambda: {"operation": call["operation"], "value": submission["value"],
                                                                    "request": request, "parameters": instance["parameters"]})
                if mapped["finished_at"] is None:
                    return
                computation_id = mapped["computation_id"]
            call = bind_call_arguments(self.store, call_id, map_computation_id=computation_id, coordinator_id=self.coordinator_id)
        if call["state"]["status"] in _TERMINAL:
            return
        if call["adapter_journal_id"] is None:
            scope = self.function(cause="call:" + call_id + ":scope", purpose="call_scope", owner=owner,
                pointer=pointer + "/arguments_scope", input_factory=lambda: {"operation": call["operation"], "arguments": call["arguments"],
                                                                           "request": request, "parameters": instance["parameters"]})
            if scope["finished_at"] is None:
                return
            permission = self.function(cause="call:" + call_id + ":permissions", purpose="call_permissions",
                owner=self.evaluation_version, pointer="/spec/permissions", input_factory=lambda: {
                    "principal": call["principal"], "service": "submit_value",
                    "arguments": {key: value for key, value in submission.items() if key != "type"}})
            if permission["finished_at"] is None:
                return
            call = prepare_call_submission(self.store, call_id, scope_computation_id=scope["computation_id"],
                permissions_computation_id=permission["computation_id"], coordinator_id=self.coordinator_id,
                sender_id=self.core_sender(measurement["connection_id"]))
        if call["adapter_journal_id"] is not None:
            reply = self.dispatch(call["adapter_journal_id"])
            if reply["terminal"] is not None or reply["unconfirmed"] is not None:
                reconcile_call_request(self.store, call_id, adapter_journal_id=call["adapter_journal_id"], coordinator_id=self.coordinator_id)

    def _feedback_work(self, actor_id):
        """Find calls whose receipt evidence may need another projection check."""
        with database(self.store) as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT c.call_id, c.updated_at,
                json_array_length(c.record_ids_json), m.connection_id
                FROM evaluation_calls c JOIN evaluation_measurements m USING(measurement_id)
                WHERE c.actor_run_id=? ORDER BY c.rowid""", (actor_id,)).fetchall()
            # Read each connection's indexed receipt history once. A correlated
            # expression lookup can scan the same connection once per call.
            method_counts = {}
            for connection in {row[3] for row in rows}:
                method_counts[connection] = dict(db.execute("""SELECT
                    json_extract(progress_json,'$.call_reconciliation.call_id'),
                    SUM(json_array_length(progress_json,'$.call_reconciliation.observations'))
                    FROM evaluation_requests WHERE channel='adapter' AND connection_id=?
                    AND method IN ('submit_call','inspect_call','cancel_call')
                    GROUP BY json_extract(progress_json,'$.call_reconciliation.call_id')""", (connection,)))
        # Both collections only grow in the ledger. Counts also detect fresh
        # receipts whose reconciliation time equals that of a previous one.
        work = []
        for call_id, updated_at, record_count, connection in rows:
            signature = (updated_at, record_count, method_counts[connection].get(call_id, 0))
            if self._completed_feedback_checks.get(call_id) != signature:
                work.append((call_id, signature))
        return work

    def feedback(self, call_id, *, receipt_signature=None):
        with database(self.store) as db:
            db.execute("BEGIN")
            call = _call_view(db, _get_call(db, call_id))
            actor_id = call["actor_run_id"]
            if (get_actor(db, actor_id)["managed"] or not _can_deliver_program(db, actor_id)
                    or not _has_measurement_started(db, actor_id, call["measurement_id"])):
                return True
            receipts = self._pending_feedback_receipts(db, call) if call["adapter_journal_id"] is not None else []
        if call["adapter_journal_id"] is None:
            if call["state"]["status"] in ("rejected", "cancelled"):
                return self.project(read_feedback_input(self.store, call_id))
            return call["state"]["status"] != "submitted"
        all_recorded = True
        for _, trigger, key in sorted(receipts, key=lambda item: (item[0]["wall_time"], item[0]["position"])):
            plan = read_feedback_input(self.store, call_id, **trigger)
            if not self.project(plan):
                return False
            with database(self.store) as db:
                recorded = _delivery(db, plan["cause"]) is not None
            all_recorded = all_recorded and recorded
            if recorded and len(self._recorded_feedback_receipts) < _MAX_CACHED_FEEDBACK_RECEIPTS:
                self._recorded_feedback_receipts.add(key)
        if (receipt_signature is not None and all_recorded
                and len(self._completed_feedback_checks) < _MAX_CACHED_FEEDBACK_RECEIPTS):
            self._completed_feedback_checks[call_id] = receipt_signature
        return True

    def _pending_feedback_receipts(self, db, call):
        """Find new or pending receipts. A cached receipt already has its immutable outbound envelope."""
        call_id = call["call_id"]
        original = _read_request(db, call["adapter_journal_id"])
        receipts = []
        for observation in original["progress"].get("call_record_observations", {}).get("observations", []):
            if observation["valid"]:
                record_id = observation["record_id"]
                key = (call_id, "record", record_id)
                if key in self._recorded_feedback_receipts:
                    continue
                row = db.execute("SELECT envelope_blob FROM evaluation_message_records WHERE record_id=?", (record_id,)).fetchone()
                kind = read_json(db, row[0])["payload"]["type"]
                if kind in ("call_status", "call_progress", "call_result"):
                    receipts.append((observation["boundary"], {"record_id": record_id}, key))
        for journal_id, in db.execute("""SELECT journal_id FROM evaluation_requests
            WHERE channel='adapter' AND connection_id=? AND method IN ('submit_call','inspect_call','cancel_call')
            AND json_extract(progress_json,'$.call_reconciliation.call_id')=? ORDER BY rowid""",
            (call["connection_id"], call_id)):
            journal = original if journal_id == original["journal_id"] else _read_request(db, journal_id)
            for observation in journal["progress"]["call_reconciliation"]["observations"]:
                digest = observation["response_digest"]
                key = (call_id, "method", journal_id, digest)
                if observation.get("valid") and key not in self._recorded_feedback_receipts:
                    trigger = {"adapter_journal_id": journal_id, "response_digest": digest}
                    receipts.append((observation["boundary"], trigger, key))
        return receipts

    def tick_channels(self):
        with database(self.store) as db:
            actors = [row[0] for row in db.execute("""SELECT run_id FROM evaluation_actors WHERE evaluation_run_id=?
                AND role='candidate' AND managed=0 ORDER BY rowid""", (self.run_id,))]
            backgrounds = [tuple(row) for row in db.execute("""SELECT a.run_id,m.measurement_id
                FROM evaluation_actors a JOIN evaluation_measurements m USING(measurement_id)
                WHERE a.evaluation_run_id=? AND a.role='background' AND a.managed=0 AND m.status='running'
                ORDER BY a.rowid""", (self.run_id,))]
            connections = [row[0] for row in db.execute("""SELECT connection_id FROM evaluation_connections WHERE evaluation_run_id=?
                AND environment_version=? AND disconnected_at IS NULL ORDER BY rowid""", (self.run_id, self.environment_version))]
        for actor_id in actors:
            with database(self.store) as db:
                active = _can_deliver_program(db, actor_id)
            combined = None
            if active:
                if type(self.candidates) is CandidateExecutionManager:
                    combined = self.candidates.try_combined_read(actor_id)
                execution = self.candidates.ensure(actor_id) if combined is None else combined[0]
            else:
                execution = self.candidates.observe(actor_id, cancel=True)
            if self._deferred_binding is not None and self._deferred_binding[0] == actor_id:
                _, measurement = self._deferred_binding
                self._deferred_binding = None
                if execution["state"]["status"] in _TERMINAL and not execution["state"]["uncertainty"]:
                    current = read_measurement(self.store, measurement["measurement_id"], include_execution_use=False)
                    if current["status"] == "running":
                        self._candidate_binding_ended(current, execution)
            if combined is not None and combined[1]:
                self.receive(actor_id, acquire=False)
            else:
                self.receive(actor_id)
        for actor_id, measurement_id in backgrounds:
            try:
                execution = self.candidates.observe(actor_id)
            except (OSError, TimeoutError):
                continue
            if self._background_terminal(execution):
                measurement = read_measurement(self.store, measurement_id)
                self._fail(measurement, {"reason": "BackgroundProgram ended during a running measurement.",
                                         "execution_id": execution["execution_id"]})
                continue
            self.receive(actor_id)
        self.recover_revoked_observations()
        for connection_id in connections:
            self.refresh_calls(connection_id)
            self.route_requests(connection_id)
            self.continuous_observations(connection_id)
            self._tick_schedules(connection_id)
        for actor_id in actors:
            self.revoke_notices(actor_id)
            pending = set()
            for call_id, signature in self._feedback_work(actor_id):
                if not self.feedback(call_id, receipt_signature=signature):
                    pending.add(read_call(self.store, call_id)["measurement_id"])
            self.end_notices(actor_id, blocked_measurements=pending)
            self.deliver(actor_id)
        for actor_id, _ in backgrounds:
            for call_id, signature in self._feedback_work(actor_id):
                self.feedback(call_id, receipt_signature=signature)
            self.deliver(actor_id)
