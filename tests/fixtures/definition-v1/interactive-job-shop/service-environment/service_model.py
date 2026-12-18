"""A cancellation request is accepted before the machine can stop its job."""

from model import JobShopModel, snapshot


class ServiceJobShopModel(JobShopModel):
    def cancel(self, state, call_id, emit):
        call = state["calls"][call_id]
        if call["status"] != "running":
            raise ValueError("Only a running job can receive a cancellation request.")
        call["cancellation_pending"] = True
        # This count records actual callback invocations, independently of the
        # Core journal. Repeating a native cancel ID must not invoke us twice.
        call["cancel_invocations"] = call.get("cancel_invocations", 0) + 1
        return snapshot(call_id, "running")

    def advance(self, state, until, emit):
        stopped = []
        for call_id, call in state["calls"].items():
            if call["status"] == "running" and call.pop("cancellation_pending", False):
                call["status"] = "cancelled"
                state["machines"][call["machine"]]["call"] = None
                stopped.append(snapshot(call_id, "cancelled"))
        return stopped + super().advance(state, until, emit)
