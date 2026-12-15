"""Real service/Adapter journals with explicit no-process advance doubles."""

import unittest
import time
from unittest.mock import Mock, patch

import test_interaction_coordinator as fixtures
from optpilot._evaluation_requests import accept_request, lookup_request, reconcile_request
from optpilot._experiment_store import database, transaction
from optpilot._interaction_services import InteractionProcedureServices


class InteractionServicesTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.InteractionCoordinatorTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.coordinator = self.f.coordinator
        self.store = self.f.store
        self.services = InteractionProcedureServices(self.coordinator)
        self.polls, self.dispatched = [], []
        self.confirm = False
        self.coordinator.poll = self.poll
        self.coordinator.dispatch = self.dispatch
        # These tests exercise service ordering only. The dedicated advance
        # receipt tests verify real committed transport and ingestion evidence.
        self.receipt = patch("optpilot._interaction_coordinator.confirm_callback_advance").start()
        self.addCleanup(patch.stopall)

    def request(self, identity, method="advance_system", **changes):
        params = {"connection_id": "interactive-connection", "until": {"next_event": True}, **changes}
        if method != "advance_system":
            params.pop("until")
        return accept_request(self.store, channel="service", scope_id=self.f.f.f.f.procedure,
            actor_run_id=self.f.f.f.f.procedure, request_id=identity, method=method, params=params,
            evaluation_run_id=self.coordinator.run_id)

    def poll(self, connection):
        self.polls.append(connection)

    def dispatch(self, identity):
        self.dispatched.append(identity)
        original = lookup_request(self.store, identity)
        if original["terminal"] is None:
            result = ({"outcome": "ok", "value": {"position": 0, "wall_time": original["accepted_at"], "system_time": 2}}
                if self.confirm else {"outcome": "unconfirmed", "error": {"code": "receipt_pending", "message": "Scripted receipt pending.", "details": None}})
            reconcile_request(self.store, identity, result)
        return lookup_request(self.store, identity)

    def invoke(self, request):
        return self.services.advance_system(self.store, request["journal_id"], request["params"])

    def test_pending_advance_polls_then_reconciles_same_original_request(self):
        request = self.request("advance-one")
        self.assertEqual(self.invoke(request)["outcome"], "unconfirmed")
        self.assertEqual(self.polls, ["interactive-connection"])
        self.assertEqual(len(self.dispatched), 2)
        self.assertEqual(self.dispatched[0], self.dispatched[1])
        self.confirm = True
        result = self.invoke(request)
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(self.invoke(request), result)
        self.assertEqual(len(set(self.dispatched)), 1)

    def test_distinct_advance_waits_for_prior_original_confirmation(self):
        first, second = self.request("one"), self.request("two", until={"seconds": 4})
        self.invoke(first)
        before = list(self.dispatched)
        pending = self.invoke(second)
        self.assertEqual(pending["outcome"], "unconfirmed")
        self.assertEqual(self.dispatched, before)
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='advance'").fetchone()[0], 1)
        self.confirm = True
        self.invoke(first)
        # The generic fixture replaces callback confirmation with a no-op;
        # represent its intended confirmed receipt for the next request gate.
        with database(self.store) as db, transaction(db):
            original = db.execute("SELECT journal_id FROM evaluation_requests WHERE parent_journal_id=? AND method='advance'",
                                  (first["journal_id"],)).fetchone()[0]
            db.execute("UPDATE evaluation_requests SET progress_json=json_set(progress_json,'$.system_advance',json('{}')) WHERE journal_id=?",
                       (original,))
        self.assertEqual(self.invoke(second)["outcome"], "ok")
        self.assertEqual(len(set(self.dispatched)), 2)

    def test_terminal_success_without_confirmed_receipt_still_blocks_new_advance(self):
        connection = "interactive-connection"
        prior = accept_request(self.store, channel="adapter", scope_id="", request_id="prior-unconfirmed",
            method="advance", params={"connection_id": connection, "until": {"next_event": True}},
            evaluation_run_id=self.coordinator.run_id, environment_version=self.coordinator.environment_version,
            connection_id=connection)
        reconcile_request(self.store, prior["journal_id"], {"outcome": "ok", "value": {
            "position": 0, "wall_time": 2, "system_time": 1}})
        request = self.request("advance-blocked")
        self.assertEqual(self.invoke(request)["outcome"], "unconfirmed")
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE parent_journal_id=? AND method='advance'",
                                        (request["journal_id"],)).fetchone()[0], 0)

    def test_advance_gate_uses_shared_system_and_excludes_only_its_own_parent(self):
        records = self.f.f.f.f.fixture
        records.open("peer-advance", run=self.coordinator.run_id)
        records.open("unrelated-advance", system="other-system", run=self.coordinator.run_id)
        parent = self.request("exact-parent", until={"from_system_time": 1, "to_system_time": 3})
        parent_id = parent["journal_id"]

        def advance(identity, connection, owner=None):
            return accept_request(self.store, channel="adapter", scope_id="", request_id=identity, method="advance",
                params={"connection_id": connection, "until": {"next_event": True}},
                evaluation_run_id=self.coordinator.run_id, environment_version=self.coordinator.environment_version,
                connection_id=connection, parent_journal_id=owner, step_key="advance:0" if owner else None)["journal_id"]

        def blocker():
            with database(self.store) as db:
                return self.services._other_advance(db, {"system_id": "system"}, parent_id)

        advance("other-system-advance", "unrelated-advance")
        advance("own-exact-child", "interactive-connection", parent_id)
        self.assertIsNone(blocker())
        peer = advance("peer-system-advance", "peer-advance")
        self.assertEqual(blocker()["journal_id"], peer)
        reconcile_request(self.store, peer, {"outcome": "failed",
            "error": {"code": "adapter_failure", "message": "The original advance failed.", "details": None}})
        self.assertIsNone(blocker())

    def test_exact_advance_yields_at_tick_and_resumes_with_the_next_child(self):
        request = self.request("exact", until={"from_system_time": 0, "to_system_time": 3})
        connection = {"connection_id": "interactive-connection", "evaluation_run_id": self.coordinator.run_id,
            "environment_version": self.coordinator.environment_version,
            "system_id": "system",
            "session": {"clock_mode": "external"},
            "adapter_description": {"extensions": {"exact_system_clock": {}}}}
        self.services._connection = Mock(return_value=connection)
        self.coordinator.environment = {"mode": "create"}
        self.coordinator._tick_schedules = Mock()
        self.coordinator.settle_system_clock_stops = Mock(return_value=True)
        boundaries = iter((1, 2, 3))

        def plan(_db, _connection, params, _at):
            start = params["until"]["from_system_time"]
            return "ok", {**params, "until": {"from_system_time": start,
                "to_system_time": min(start + 1, params["until"]["to_system_time"])}}

        def reconcile(identity):
            system_time = next(boundaries)
            value = {"position": system_time, "wall_time": 10 + system_time, "system_time": system_time}
            reconcile_request(self.store, identity, {"outcome": "ok", "value": value}, at=time.time() + system_time)
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_requests SET progress_json=json_set(progress_json,'$.system_advance',json('{}')) WHERE journal_id=?",
                           (identity,))
            return lookup_request(self.store, identity)

        with patch("optpilot._interaction_services._system_advance_plan", side_effect=plan), \
                patch("optpilot._interaction_services._advance_emitted_request", side_effect=(True, False)), \
                patch.object(self.coordinator, "reconcile_advance", side_effect=reconcile):
            first = self.invoke(request)
            self.assertEqual(first["outcome"], "ok", first)
            self.assertEqual(first["value"]["system_time"], 1)
            saved = lookup_request(self.store, request["journal_id"])["progress"]["exact_advance"]
            self.assertTrue(saved["completed"])
            self.assertEqual(saved["system_time"], 1)
            self.assertEqual(self.invoke(request), first)
            second_request = self.request("exact-next", until={"from_system_time": 1, "to_system_time": 3})
            # A fresh Procedure intent resumes from the returned boundary.
            second = self.invoke(second_request)
            self.assertEqual(second["value"]["system_time"], 3)
        with database(self.store) as db:
            children = [lookup_request(self.store, row[0]) for row in db.execute(
                "SELECT journal_id FROM evaluation_requests WHERE method='advance' ORDER BY rowid")]
        advances = [item for item in children if item["method"] == "advance"]
        self.assertEqual([item["step_key"] for item in advances], ["advance:0", "advance:0", "advance:1"])
        self.assertEqual([item["params"]["until"] for item in advances], [
            {"from_system_time": 0, "to_system_time": 1}, {"from_system_time": 1, "to_system_time": 2},
            {"from_system_time": 2, "to_system_time": 3}])

    def test_exact_advance_waits_for_final_stop_computation_then_replays_boundary(self):
        request = self.request("exact-pending-stop", until={"from_system_time": 0, "to_system_time": 3})
        connection = {"connection_id": "interactive-connection", "evaluation_run_id": self.coordinator.run_id,
            "environment_version": self.coordinator.environment_version, "system_id": "system",
            "session": {"clock_mode": "external"},
            "adapter_description": {"extensions": {"exact_system_clock": {}}}}
        self.services._connection = Mock(return_value=connection)
        self.coordinator.environment = {"mode": "create"}
        self.coordinator.settle_system_clock_stops = Mock(side_effect=(False, True))
        self.services._exact_owner_closed = Mock(return_value=True)

        def plan(_db, _connection, params, _at):
            return "ok", {**params, "until": {"from_system_time": 0, "to_system_time": 1}}

        def reconcile(identity):
            value = {"position": 1, "wall_time": 11, "system_time": 1}
            reconcile_request(self.store, identity, {"outcome": "ok", "value": value}, at=time.time() + 1)
            with database(self.store) as db, transaction(db):
                db.execute("UPDATE evaluation_requests SET progress_json=json_set(progress_json,'$.system_advance',json('{}')) WHERE journal_id=?",
                           (identity,))
            return lookup_request(self.store, identity)

        with patch("optpilot._interaction_services._system_advance_plan", side_effect=plan), \
                patch.object(self.coordinator, "reconcile_advance", side_effect=reconcile):
            pending = self.invoke(request)
            self.assertEqual(pending["outcome"], "unconfirmed")
            completed = self.invoke(request)
            self.assertEqual(completed["value"]["system_time"], 1)
            self.assertEqual(self.invoke(request), completed)
        self.coordinator.settle_system_clock_stops.assert_has_calls([
            unittest.mock.call([], {"position": 1, "wall_time": 11, "system_time": 1}),
            unittest.mock.call([], {"position": 1, "wall_time": 11, "system_time": 1})])
        self.services._exact_owner_closed.assert_called_once_with([])
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE parent_journal_id=? AND method='advance'",
                                        (request["journal_id"],)).fetchone()[0], 1)

    def test_unknown_connection_has_no_adapter_intent(self):
        request = self.request("bad", connection_id="another")
        with self.assertRaises(ValueError):
            self.invoke(request)
        self.assertEqual(self.dispatched, [])

    def test_list_requests_is_scoped_to_owned_connection(self):
        self.f.f.f.request("J17")
        request = self.request("list", method="list_requests")
        result = self.services.list_requests(self.store, request["journal_id"], request["params"])
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual([row["request_id"] for row in result["value"]], ["J17"])

    def test_close_waits_for_original_advance_without_dispatching_close(self):
        self.invoke(self.request("advance-one"))
        request = self.request("close", method="close_system", action="terminate")
        result = self.services.close_system(self.store, request["journal_id"], request["params"])
        self.assertEqual(result["outcome"], "unconfirmed")
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE channel='adapter' AND method='close'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE method='advance'").fetchone()[0], 1)

    def test_close_waits_for_original_candidate_service_without_dispatching_close(self):
        self.coordinator.refresh_advances = Mock(return_value=True)
        self.coordinator.refresh_candidate_services = Mock(return_value=False)
        request = self.request("close", method="close_system", action="terminate")
        result = self.services.close_system(self.store, request["journal_id"], request["params"])
        self.assertEqual(result["outcome"], "unconfirmed")
        self.coordinator.refresh_candidate_services.assert_called_once_with()
        with database(self.store) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluation_requests WHERE channel='adapter' AND method='close'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
