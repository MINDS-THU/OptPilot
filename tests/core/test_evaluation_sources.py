"""Declared Sources, authorization and immutable read-window selection."""

import copy
import unittest

from optpilot._evaluation_records import ingest_poll, register_message_stream
from optpilot._evaluation_requests import accept_request, reconcile_request
from optpilot._evaluation_results import admit_score, read_score
from optpilot._evaluation_sources import read_function_sources, score_source_resolver
from optpilot._evaluation_store import put_json, record_issue
from optpilot._experiment_store import database, encode, transaction

import test_evaluation_results as _fixture
from test_evaluation_results import boundary


class EvaluationSourcesTests(unittest.TestCase):
    save = _fixture.EvaluationResultsTest.save
    launch = _fixture.EvaluationResultsTest.launch
    connection = _fixture.EvaluationResultsTest.connection
    measurement = _fixture.EvaluationResultsTest.measurement
    request = _fixture.EvaluationResultsTest.request
    finish = _fixture.EvaluationResultsTest.finish

    def setUp(self):
        self.declarations = {
            "all_parameters": {"kind": "parameters"},
            "history": {"kind": "events", "name": "tick", "take": "history", "window": "measurement", "missing": "pass"},
            "latest": {"kind": "events", "name": "tick", "take": "latest", "window": "measurement", "missing": "pass"},
            "system": {"kind": "events", "name": "tick", "take": "history", "window": "system", "missing": "pass"},
            "calls": {"kind": "calls", "name": "set", "take": "history", "window": "measurement", "missing": "pass"},
            "system_calls": {"kind": "calls", "name": "set", "take": "history", "window": "system", "origin": "system", "missing": "pass"},
        }
        self.score_override = {"sources": self.declarations}
        _fixture.EvaluationResultsTest.setUp(self)
        register_message_stream(self.store, connection_id="connection-one", sender_id="allowed", coordinator_id="coordinator", at=3)
        register_message_stream(self.store, connection_id="connection-one", sender_id="private", coordinator_id="coordinator", at=3)
        register_message_stream(self.store, connection_id="connection-two", sender_id="other-system", coordinator_id="coordinator", at=3)
        self.sequence = {}

    def add(self, position, payload=None, *, sender="allowed", time=6, system="system-one"):
        sequence = self.sequence.get(sender, 0) + 1
        self.sequence[sender] = sequence
        identity = f"{sender}-{sequence}"
        payload = payload or {"type": "event", "event": "tick", "data": position}
        envelope = {"message_id": identity, "sender_id": sender, "system_id": system, "sequence": sequence,
                    "system_time": None, "payload": payload}
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_message_records
                (record_id,system_id,position,wall_time,message_id,sender_id,sequence,envelope_blob,payload_type,call_id)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (identity, system, position, time, identity, sender, sequence,
                put_json(db, envelope), payload["type"], payload.get("call_id") or payload.get("snapshot", {}).get("call_id")))
        return identity

    def context(self):
        return {"measurement_id": "m1", "measurement_start": boundary(2, 4), "measurement_end": boundary(5, 7),
                "read_at": boundary(10, 10), "interval": {"start": boundary(2, 4), "end": boundary(5, 7)}}

    def resolve(self, *, senders=None, context=None):
        return read_function_sources(self.store, "m1", slot="score", context=context or self.context(),
                                     sender_ids=["allowed"] if senders is None else senders)

    def gap(self, *, position=4, time=6, events=None, connection="connection-one", discontinuities=None):
        with database(self.store) as db, transaction(db):
            return record_issue(db, "poll_gap", {"connection_id": connection, "ingestion_boundary": boundary(position, time),
                "events": ["tick"] if events is None else events, "discontinuities": discontinuities or []}, system_id="system-one")

    def test_half_open_measurement_window_system_history_and_authorized_senders(self):
        self.add(1, time=3)
        self.add(2, time=4)
        chosen = self.add(3)
        self.add(4, sender="private")
        last = self.add(5, time=7)
        late = self.add(6, time=9)
        self.add(7, sender="other-system", system="system-two")
        value = self.resolve()
        sources = value["input"]["sources"]
        self.assertEqual([r["record_id"] for r in sources["history"]["value"]], [chosen, last])
        self.assertEqual(sources["latest"]["value"]["record_id"], last)
        self.assertEqual([r["position"] for r in sources["system"]["value"]], [1, 2, 3, 5, 6])
        self.assertIn(late, value["evidence"]["record_ids"])
        self.assertNotIn("private-1", value["evidence"]["record_ids"])

    def test_complete_empty_history_latest_unavailable_and_null_parameters(self):
        value = self.resolve()
        self.assertEqual(value["input"]["sources"]["history"], {"available": True, "value": []})
        self.assertEqual(value["input"]["sources"]["latest"], {"available": False})
        self.assertEqual(value["input"]["sources"]["all_parameters"], {"available": True, "value": None})
        self.assertEqual(value["missing_error"], [])

    def test_authorization_is_explicit_and_does_not_expand_to_other_system(self):
        self.assertFalse(self.resolve(senders=[])["input"]["sources"]["history"]["available"])
        for senders in (["other-system"], ["absent"], ["allowed", "allowed"], "allowed"):
            with self.subTest(senders=senders), self.assertRaises(ValueError):
                self.resolve(senders=senders)

    def test_confirmed_gap_invalidates_history_and_latest_but_not_parameters(self):
        self.add(3)
        issue = self.gap()
        value = self.resolve()
        self.assertFalse(value["input"]["sources"]["history"]["available"])
        self.assertFalse(value["input"]["sources"]["latest"]["available"])
        self.assertIn("history", value["evidence"]["gaps"])
        self.assertIn(issue, value["evidence"]["errors"]["history"])
        self.assertTrue(value["input"]["sources"]["all_parameters"]["available"])
        # Completeness failed, so no record value was delivered to the function.
        self.assertEqual(value["evidence"]["record_ids"], [])

    def test_old_gap_does_not_poison_new_measurement_but_remains_in_system_history(self):
        self.gap(position=2, time=4)
        value = self.resolve()["input"]["sources"]
        self.assertTrue(value["history"]["available"])
        self.assertFalse(value["system"]["available"])

    def test_late_gap_stops_at_sealed_end_and_empty_poll_gap_uses_ingestion_time(self):
        self.gap(position=5, time=9)
        value = self.resolve()["input"]["sources"]
        self.assertTrue(value["history"]["available"])
        self.assertFalse(value["system"]["available"])
        self.gap(position=2, time=6)
        self.assertFalse(self.resolve()["input"]["sources"]["history"]["available"])

    def test_unrelated_event_gap_does_not_invalidate_named_event(self):
        self.gap(events=["another-event"])
        value = self.resolve()
        self.assertTrue(value["input"]["sources"]["history"]["available"])

    def test_call_history_keeps_messages_and_does_not_fabricate_terminal_results(self):
        self.add(3, {"type": "call", "call_id": "external", "operation": "set", "arguments": 0})
        self.add(4, {"type": "call_result", "call_id": "external", "result": None})
        value = self.resolve()["input"]["sources"]
        self.assertEqual(value["calls"]["value"], [])  # No ownership by this measurement.
        self.assertEqual([r["payload"]["type"] for r in value["system_calls"]["value"]], ["call", "call_result"])
        self.assertIsNone(value["system_calls"]["value"][-1]["payload"]["result"])

    def test_unresolved_call_cannot_silently_become_complete_empty_system_history(self):
        self.add(3, {"type": "call_result", "call_id": "unknown", "result": 0})
        value = self.resolve()
        self.assertFalse(value["input"]["sources"]["system_calls"]["available"])
        self.assertIn("no known operation", value["evidence"]["errors"]["system_calls"])
        self.assertNotIn("system_calls", value["evidence"]["gaps"])

    def test_future_call_intent_does_not_resolve_past_unknown_result(self):
        self.add(3, {"type": "call_result", "call_id": "unknown", "result": 0})
        self.add(11, {"type": "call", "call_id": "unknown", "operation": "set", "arguments": 1}, time=11)
        self.assertFalse(self.resolve()["input"]["sources"]["system_calls"]["available"])

    def test_private_call_intent_does_not_classify_authorized_unknown_update(self):
        self.add(1, {"type": "call", "call_id": "private-call", "operation": "set", "arguments": 1}, sender="private")
        self.add(3, {"type": "call_result", "call_id": "private-call", "result": 0})
        value = self.resolve()
        self.assertFalse(value["input"]["sources"]["system_calls"]["available"])
        self.assertEqual(value["evidence"]["record_ids"], [])

    def test_local_call_ownership_filters_measurement_without_reading_mutable_result(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_measurements SET connection_id='connection-one' WHERE measurement_id='m2'")
            for identity, measurement in (("mine", "m1"), ("theirs", "m2")):
                actor = db.execute("SELECT run_id FROM evaluation_actors WHERE role='candidate' LIMIT 1").fetchone()[0]
                db.execute("""INSERT INTO evaluation_control_assignments
                    (assignment_id,measurement_id,source_key,actor_run_id,active,control_blob,granted_scope_json)
                    VALUES (?,?,?,?,1,?,'{}')""", (identity, measurement, identity, actor, put_json(db, None)))
                db.execute("""INSERT INTO evaluation_calls
                    (call_id,actor_run_id,submission_id,submission_blob,submission_digest,measurement_id,assignment_id,
                     assignment_revision,operation,principal_json,state_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,0,'set','{}',?,3,6)""",
                    (identity, actor, identity, put_json(db, {}), "selector-fixture", measurement, identity,
                     encode({"result_status": "available", "result": "must-not-be-selected"})))
        self.add(3, {"type": "call_result", "call_id": "mine", "result": 1})
        self.add(4, {"type": "call_result", "call_id": "theirs", "result": 2})
        sources = self.resolve()["input"]["sources"]
        self.assertEqual([r["payload"]["result"] for r in sources["calls"]["value"]], [1])
        self.assertEqual([r["payload"]["result"] for r in sources["system_calls"]["value"]], [1, 2])

    def test_saved_boundaries_and_function_slot_are_enforced(self):
        for key, value in (("measurement_id", "m2"), ("measurement_end", boundary(6, 7)), ("read_at", boundary(99, 10))):
            context = self.context()
            context[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.resolve(context=context)
        with self.assertRaises(ValueError):
            read_function_sources(self.store, "m1", slot="arbitrary", context=self.context(), sender_ids=[])

    def test_score_admission_freezes_real_selection_and_retries_do_not_reread(self):
        self.add(3)
        bindings = {"m1": ["allowed"]}
        resolver = score_source_resolver(senders_by_measurement=bindings)
        bindings["m1"] = ["private"]
        request = self.request("score-source", ["m1"])
        score = admit_score(self.store, request["journal_id"], resolve_sources=resolver, at=10)
        self.assertEqual(score["input"]["samples"][0]["sources"]["history"]["value"][0]["position"], 3)
        self.add(4)
        again = admit_score(self.store, request["journal_id"], resolve_sources=resolver, at=11)
        self.assertEqual(again["input"], score["input"])

    def test_late_poll_uses_ingestion_cut_without_changing_original_score(self):
        # Start after two omitted fixture records and seal after the first poll.
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE evaluation_systems SET last_position=2,boundary_json=? WHERE system_id='system-one'",
                       (encode(boundary(2, 4)),))
            db.execute("UPDATE evaluation_measurements SET end_json=? WHERE measurement_id='m1'",
                       (encode(boundary(3, 7, 50)),))

        def poll(sequence, after, at, event_clock):
            cursor = f"tick-{sequence}"
            request = accept_request(self.store, channel="adapter", scope_id="", request_id=cursor, method="poll",
                                     params={"connection_id": "connection-one", "after": after, "limit": 1},
                                     evaluation_run_id=self.run["id"], environment_version=self.environment,
                                     connection_id="connection-one", at=at - 1)
            envelope = {"message_id": cursor, "sender_id": "allowed", "system_id": "system-one", "sequence": sequence,
                        "system_time": event_clock, "payload": {"type": "event", "event": "tick", "data": sequence}}
            reconcile_request(self.store, request["journal_id"], {"outcome": "ok", "value": {
                "messages": [envelope], "cursor": cursor, "gap": False, "boundary": boundary(sequence + 2, at - 1, 55),
            }}, at=at - 0.5)
            receipt = ingest_poll(self.store, poll_journal_id=request["journal_id"], coordinator_id="coordinator", received_at=at)
            return receipt["record_ids"][0]

        first_record = poll(1, None, 6, 45)
        resolver = score_source_resolver(senders_by_measurement={"m1": ["allowed"]})
        first = self.request("before-late-ingestion", ["m1"])
        score = admit_score(self.store, first["journal_id"], resolve_sources=resolver, at=10)
        self.finish(score, value=1)
        original = read_score(self.store, score["score_id"])
        late_record = poll(2, "tick-1", 13, 41)
        retry = admit_score(self.store, first["journal_id"], resolve_sources=resolver, at=14)
        self.assertEqual(retry, original)

        second = accept_request(self.store, channel="service", scope_id=self.run["procedure_run_id"],
                                actor_run_id=self.run["procedure_run_id"], request_id="after-late-ingestion", method="score",
                                params={"measurement_ids": ["m1"]}, at=14)
        current = admit_score(self.store, second["journal_id"], resolve_sources=resolver, at=14)
        self.assertNotEqual(current["score_id"], original["score_id"])
        before, after = [item["input"]["samples"][0] for item in (original, current)]
        self.assertEqual(before["context"]["read_at"], boundary(3, 10))
        self.assertEqual(after["context"]["read_at"], boundary(4, 14))
        self.assertEqual(before["sources"]["history"]["value"], after["sources"]["history"]["value"])
        history = after["sources"]["history"]["value"]
        system = after["sources"]["system"]["value"]
        self.assertEqual([r["record_id"] for r in history], [first_record])
        self.assertEqual([r["record_id"] for r in system], [first_record, late_record])
        self.assertEqual([(r["position"], r["wall_time"], r["system_time"]) for r in system], [(3, 6, 45), (4, 13, 41)])
        self.assertEqual(read_score(self.store, original["score_id"])["result"], original["result"])

    def test_parameter_pointer_escapes_arrays_null_and_zero(self):
        from optpilot._evaluation_sources import _pointer

        parameters = {"a/b": {"~": [None, 0, False]}, "": "empty-key"}
        original = copy.deepcopy(parameters)
        for pointer, expected in (("/a~1b/~0/0", None), ("/a~1b/~0/1", 0), ("/a~1b/~0/2", False), ("/", "empty-key")):
            self.assertEqual(_pointer(parameters, pointer), (True, expected))
        for pointer in ("/a~1b/~0/01", "/a~1b/~0/-", "/a~1b/~0/3", "/missing", "/a~1b/~0/" + "9" * 5000):
            self.assertEqual(_pointer(parameters, pointer), (False, None))
        for pointer in ("a", "/~2"):
            with self.assertRaises(ValueError):
                _pointer(parameters, pointer)
        self.assertEqual(parameters, original)

    def test_initial_context_uses_saved_start_and_initial_check_requires_declared_index(self):
        context = self.context()
        context["measurement_end"] = None
        context["read_at"] = context["measurement_start"]
        context["interval"] = {"start": context["read_at"], "end": context["read_at"]}
        result = read_function_sources(self.store, "m1", slot="context", context=context, sender_ids=[])
        self.assertEqual(result["input"]["sources"], {})
        self.assertEqual(result["owner_version"], self.task)
        self.assertEqual(result["function_pointer"], "/spec/context/project")
        with self.assertRaises(ValueError):
            read_function_sources(self.store, "m1", slot="initial_check", context=context, sender_ids=[], condition_index=0)


if __name__ == "__main__":
    unittest.main()
