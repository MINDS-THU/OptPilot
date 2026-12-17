"""Advance each authorized preparation through the callback Adapter."""

from ._evaluation_call_updates import reconcile_call_request
from ._evaluation_calls import read_call
from ._evaluation_computations import read_computation
from ._evaluation_measurements import read_measurement
from ._evaluation_preparation import (
    admit_preparation_call, check_preparation_permission, finish_preparation_source, preparation_permission_input,
    prepare_preparation_intent, reject_unresolved_preparation_permission,
)
from ._evaluation_requests import lookup_request
from ._experiment_store import database
from .function_runtime import run_computation


_TERMINAL_FAILURE = {"failed", "cancelled", "rejected"}


def _fail(coordinator, measurement, call, reason, **evidence):
    coordinator._fail(measurement, {"reason": reason, "preparation_call_id": call["call_id"],
                                    "prepare_index": call["principal"]["prepare_index"], **evidence})
    return False


def advance_preparations(coordinator, measurement, declarations):
    """Return true once all preparations succeeded and released their grants."""
    identity = measurement["measurement_id"]
    with database(coordinator.store) as db:
        completed = {row[0] for row in db.execute("""SELECT prepare_index FROM evaluation_actors
            WHERE measurement_id=? AND prepare_index IS NOT NULL AND activity_ended_at IS NOT NULL""", (identity,))}
    for index in range(len(declarations)):
        if index in completed:
            continue
        measurement = read_measurement(coordinator.store, identity)
        if measurement["status"] != "preparing":
            return False
        assignment = next(item for item in measurement["assignments"] if item["source_key"] == f"prepare:{index}")
        call = admit_preparation_call(coordinator.store, identity, index, coordinator_id=coordinator.coordinator_id)
        if call["state"]["status"] in _TERMINAL_FAILURE:
            return _fail(coordinator, measurement, call, "Preparation call did not succeed.", state=call["state"])
        if call["adapter_journal_id"] is None:
            try:
                permission = coordinator.function(cause="call:" + call["call_id"] + ":prepare_permissions",
                    purpose="call_prepare_permissions", owner=coordinator.evaluation_version, pointer="/spec/permissions",
                    input_factory=lambda: preparation_permission_input(call))
            except (OSError, ValueError) as error:
                call = reject_unresolved_preparation_permission(coordinator.store, call["call_id"], str(error),
                                                                 coordinator_id=coordinator.coordinator_id)
                return _fail(coordinator, measurement, call, "Preparation permission could not be resolved.", state=call["state"])
            if permission["finished_at"] is None:
                return False
            call = check_preparation_permission(coordinator.store, call["call_id"], permission["computation_id"],
                                                coordinator_id=coordinator.coordinator_id)
            if call["state"]["status"] == "rejected":
                return _fail(coordinator, measurement, call, "Preparation permission was denied.", state=call["state"])
            if not coordinator._control(measurement, assignment, True):
                return False
            if read_measurement(coordinator.store, identity)["status"] != "preparing":
                return False
            call = prepare_preparation_intent(coordinator.store, call["call_id"], permission["computation_id"],
                                              coordinator_id=coordinator.coordinator_id,
                                              sender_id=coordinator.core_sender(measurement["connection_id"]))
        journal = lookup_request(coordinator.store, call["adapter_journal_id"])
        if journal["terminal"] is None:
            journal = coordinator.dispatch(journal["journal_id"])
        if journal["terminal"] is not None or journal["unconfirmed"] is not None:
            reconcile_call_request(coordinator.store, call["call_id"], adapter_journal_id=journal["journal_id"],
                                   coordinator_id=coordinator.coordinator_id)
        terminal = journal["terminal"]
        if terminal is not None and terminal["outcome"] != "ok":
            return _fail(coordinator, measurement, call, "Preparation call submission did not succeed.",
                         adapter_journal_id=journal["journal_id"], reply=terminal)
        if terminal is None and journal["unconfirmed"] is not None:
            return _fail(coordinator, measurement, call, "Preparation call acceptance could not be confirmed.",
                         adapter_journal_id=journal["journal_id"], reply=journal["unconfirmed"])
        coordinator.refresh_calls(measurement["connection_id"])
        call = read_call(coordinator.store, call["call_id"])
        state = call["state"]
        if state["status"] in _TERMINAL_FAILURE or state["uncertainty"]:
            return _fail(coordinator, measurement, call, "Preparation call execution did not confirm success.", state=state)
        if journal["terminal"] is None or state["status"] != "succeeded":
            return False
        measurement = read_measurement(coordinator.store, identity)
        current = next(item for item in measurement["assignments"] if item["assignment_id"] == assignment["assignment_id"])
        if not coordinator._control(measurement, current, False):
            return False
        finish_preparation_source(coordinator.store, call["call_id"], coordinator_id=coordinator.coordinator_id)
    return True


def settle_preparation_permissions(coordinator, measurement):
    """Obtain results for permissions already started before closing."""
    with database(coordinator.store) as db:
        rows = db.execute("""SELECT c.computation_id FROM evaluation_computations c
            JOIN evaluation_calls a ON c.cause_key='call:'||a.call_id||':prepare_permissions'
            WHERE c.evaluation_run_id=? AND c.purpose='call_prepare_permissions' AND a.measurement_id=?""",
            (measurement["evaluation_run_id"], measurement["measurement_id"])).fetchall()
    settled = True
    for row in rows:
        computation = read_computation(coordinator.store, row["computation_id"])
        if computation["finished_at"] is None:
            result = run_computation(coordinator.store, row["computation_id"], backend=coordinator.function_backend)
            settled = result["finished_at"] is not None and settled
    return settled
