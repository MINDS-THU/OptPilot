"""Current authorization for sending a saved CandidateInput envelope.

The message ledger is immutable evidence. Reading it does not grant permission
to send those bytes again. The serial coordinator checks this gate immediately
before each provider delivery, including initial delivery after a crash.
"""

from __future__ import annotations

from ._evaluation_program_messages import _actor, _authorize_reward, _can_deliver_program, _read_program_message
from ._evaluation_system_requests import ReplyPermissionError, _resolve_reply_handle
from ._experiment_store import database


def authorized_program_input(store, actor_run_id, message_id):
    """Return the exact original envelope, or None after authority is revoked.

    Retained Candidates can still receive their own prior call feedback after a
    measurement ends. Request observations additionally require the original
    live reply assignment. Filtering never renumbers the stored sequence.
    Continuous observations require their original admitted projection proof.
    Saved rewards retain their original recipient and successful computation.
    """
    with database(store) as db:
        db.execute("BEGIN")
        message = _read_program_message(db, actor_run_id, "outbound", message_id)
        if not _can_deliver_program(db, actor_run_id):
            return None
        envelope = message["envelope"]
        payload = envelope["payload"]
        if payload["type"] == "observation":
            from ._evaluation_projections import _matches_finished_projection, _saved_plan
            from ._continuous_observations import current_observation_authority
            row = db.execute("""SELECT * FROM evaluation_computations WHERE purpose='decision_observe'
                AND json_extract(CASE WHEN json_valid(cause_key) THEN cause_key ELSE '{}' END,'$.delivery_id')=?""",
                (message_id,)).fetchone()
            if row is not None:
                cause = _saved_plan(db, row)["cause"]
                if (cause["actor_run_id"] != actor_run_id or not current_observation_authority(db, cause)
                        or not _matches_finished_projection(db, row, cause, message)):
                    return None
            elif "reply_handle" not in payload or payload["phase"] == "update":
                return None
            else:
                # Legacy on_request storage callers remain supported. Every
                # continuous envelope, including its request initial, needs its
                # admitted source/cause proof before actual delivery or replay.
                from ._evaluation_projections import _definition
                _, _, _, decision, _ = _definition(db, actor_run_id, payload["measurement_id"], payload["decision"])
                if decision["observe"].get("delivery", "on_request") == "continuous":
                    return None
                try:
                    _resolve_reply_handle(db, payload["reply_handle"], actor_run_id=actor_run_id,
                        measurement_id=payload["measurement_id"], decision=payload["decision"], operation=payload["operation"])
                except ReplyPermissionError:
                    return None
        if payload["type"] == "reward":
            _authorize_reward(db, _actor(db, actor_run_id), envelope, message["first_recorded_at"])
        if payload["type"] in ("background_started", "background_ended"):
            actor = _actor(db, actor_run_id)
            if actor["role"] != "background" or actor["measurement_id"] != payload["measurement_id"]:
                return None
            if payload["type"] == "background_started":
                from ._evaluation_measurements import _get_measurement

                measurement = _get_measurement(db, payload["measurement_id"])
                if measurement["status"] not in ("preparing", "running"):
                    return None
        return envelope
