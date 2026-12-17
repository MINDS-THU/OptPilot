"""Read-only activity inspection: complete ownership, bounded bytes and cursors."""

import base64
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot import _evaluation_activity_queries as activity
from optpilot._active_schemas import EXPERIMENT_SCHEMA
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, read_database, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import admit_evaluation, allocate_evaluation
from optpilot.evaluation_queries import evaluation_activity_detail, evaluation_activity_page


class EvaluationActivityQueriesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "declaration.txt").write_text("No program executes in this fixture.\n")
        self.seed_store(self.root / "store")

    def seed_store(self, store):
        self.store = store
        resource = freeze_directory(self.store, self.source)
        program = {"source": resource, "command": ["never-run"], "options_schema": {"type": "null"}}
        self.document = {"$schema": DEFINITION_SCHEMA, "kind": "Evaluation", "spec": {
            "instances": [], "participants": {}, "assignments": [], "procedure": program,
            "procedure_options": None, "environments": {}, "permissions": {"source": resource, "command": ["never-run"]},
            "trials": {}, "budget": {"limits": []}, "report": {},
        }}
        self.version = register_definition(self.store, self.document, artifact_id="evaluation")["ref"]
        self.actors = {}
        for run in ("a", "b"):
            allocate_evaluation(self.store, self.version,
                                {"$schema": DEFINITION_SCHEMA, "kind": "RuntimeSettings",
                                 "spec": {"backends": {}, "participants": {}}}, run_id=run, at=1)
            self.actors[run] = admit_evaluation(self.store, run, resolution={}, at=2)["procedure_run_id"]
            with database(self.store) as db, transaction(db):
                self.blob = put_json(db, {"never_read": "secret input"})
                db.execute("""INSERT INTO evaluation_candidate_runs(id,evaluation_run_id,participant,candidate_version,task_version,created_at)
                    VALUES (?,?,'candidate',?,?,1)""", ("candidate-" + run, run, self.version, self.version))
                db.execute("""INSERT INTO evaluation_requests(journal_id,channel,scope_id,request_id,evaluation_run_id,
                    actor_run_id,method,params_blob,content_digest,accepted_at) VALUES (?,'service',?,?,?,?,'open',?,'digest',1)""",
                    ("request-" + run, self.actors[run], "open", run, self.actors[run], self.blob))
                db.execute("""INSERT INTO evaluation_systems(system_id,coordinator_id,clock_mode,boundary_json,first_seen_at)
                    VALUES (?,?,'external','{}',1)""", ("system-" + run, "coordinator-" + run))
                db.execute("""INSERT INTO evaluation_connections(connection_id,evaluation_run_id,environment_version,system_id,
                    open_journal_id,initial_blob,events_json,adapter_description_json,resolution_json,session_json,opened_at)
                    VALUES (?,?,?,?,?,?,'[]','{}','{}','{}',1)""",
                    ("connection-" + run, run, self.version, "system-" + run, "request-" + run, self.blob))
            self.measurement("measurement-" + run, run)
            with database(self.store) as db, transaction(db):
                db.execute("""INSERT INTO evaluation_control_assignments(assignment_id,measurement_id,source_key,
                    actor_run_id,active,control_blob,granted_scope_json) VALUES (?,?,'test',?,1,?,'{}')""",
                    ("assignment-" + run, "measurement-" + run, self.actors[run], self.blob))

    def measurement(self, identity, run="a"):
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_measurements(measurement_id,submission_id,submission_blob,submission_digest,
                evaluation_run_id,participant,purpose,task_instance_version,candidate_version,candidate_run_id,
                connection_id,status,start_json,created_at,updated_at)
                VALUES (?,?,?,'digest',?,'candidate','final',?,?,?,?,'running','{"position":9007199254740993}',3,4)""",
                (identity, "submission-" + identity, self.blob, run, self.version, self.version,
                 "candidate-" + run, "connection-" + run))

    def call(self, identity, run="a", actor_run=None):
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_calls(call_id,actor_run_id,submission_id,submission_blob,
                submission_digest,measurement_id,assignment_id,assignment_revision,operation,principal_json,
                request_id,state_json,created_at,updated_at) VALUES (?,?,?,?,'digest',?,?,0,'act','{}',?,?,3,4)""",
                (identity, self.actors[actor_run or run], "submission-" + identity, self.blob, "measurement-" + run,
                 "assignment-" + run, "request-" + run,
                 encode({"status": "running", "uncertainty": False, "result_status": "pending"})))

    def execution(self, identity, owners=("a",), links=None, cause=None):
        if links is None:
            links = [{"kind": "evaluation_run", "id": run} for run in owners]
        with database(self.store) as db, transaction(db):
            db.execute("""INSERT INTO evaluation_executions(execution_id,backend_id,submission_id,backend_execution_id,
                backend_binding_json,backend_description_json,input_blob,prepared_json,request_blob,request_digest,
                versions_json,state_json,result_json,links_json,cause_journal_id,created_at,updated_at)
                VALUES (?,'backend',?,'same-native','{"credentials":"secret credential"}','{}',?,'{}',?,'digest','[]',?,?,?, ?,3,4)""",
                (identity, "submission-" + identity, self.blob, self.blob,
                 encode({"status": "running", "uncertainty": True, "native": None}),
                 '{"status":"available","value":9007199254740993,"decimal":1.00000000000000000001}', encode(links), cause))

    def edit(self, sql, values=()):
        with database(self.store) as db, transaction(db):
            db.execute(sql, values)

    def page(self, kind, run="a", **kwargs):
        return evaluation_activity_page(self.store, self.version, run, kind=kind, **kwargs)

    def detail(self, kind, identity, run="a", **kwargs):
        return evaluation_activity_detail(self.store, self.version, run, kind=kind, identity=identity, **kwargs)

    @contextmanager
    def legacy_writer(self, version):
        schema = replace(EXPERIMENT_SCHEMA, migrations=EXPERIMENT_SCHEMA.migrations[:version])
        with patch("optpilot._experiment_store.EXPERIMENT_SCHEMA", schema):
            self.seed_store(self.root / f"store-v{version}")
            yield

    def test_execution_use_migration_keeps_order_exact_json_and_read_only_compatibility(self):
        identity = "measurement-a"
        oldest = '{"execution_id":"first-执行","start":{"position":9007199254740993,"wall_time":1.0000000000000001}}'
        newest = '{"execution_id":"second","start":{"position":7},"end":{"position":8}}'
        legacy = f"[{oldest},{newest}]"
        with self.legacy_writer(18):
            self.execution("first-执行")
            self.execution("second")
            self.edit("UPDATE evaluation_measurements SET execution_use_json=? WHERE measurement_id=?", (legacy, identity))

        before = self.detail("measurement", identity)
        self.assertEqual(before["status"], "available")
        self.assertIn(legacy, before["detail_json"])
        with read_database(self.store) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 18)

        with database(self.store) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], EXPERIMENT_SCHEMA.version)
            rows = db.execute("SELECT ordinal,execution_id,use_json FROM evaluation_execution_uses ORDER BY ordinal")
            self.assertEqual([tuple(row) for row in rows], [(0, "first-执行", oldest), (1, "second", newest)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.detail("measurement", identity), before)
        limit = len(before["detail_json"].encode("utf-8"))
        self.assertEqual(self.detail("measurement", identity, max_bytes=limit), before)
        self.assertEqual(self.detail("measurement", identity, max_bytes=limit - 1)["status"], "too_large")

    def test_metadata_detail_and_json_precision_for_all_kinds(self):
        self.call("call-a")
        self.execution("execution-a")
        for kind, identity in (("call", "call-a"), ("execution", "execution-a"), ("measurement", "measurement-a")):
            with self.subTest(kind=kind):
                page = self.page(kind)
                self.assertEqual(page["status"], "available")
                self.assertEqual(page["page"]["limit"], 10)
                self.assertEqual([item["id"] for item in page["page"]["items"]], [identity])
                detail = self.detail(kind, identity)
                self.assertEqual(detail["metadata"], page["page"]["items"][0])
                self.assertEqual(detail["status"], "available")
                self.assertNotIn("secret", json.dumps(detail))
        raw = self.detail("execution", "execution-a")["detail_json"]
        self.assertIn("9007199254740993", raw)
        self.assertIn("1.00000000000000000001", raw)
        self.assertEqual(json.loads(raw)["result"]["value"], 9007199254740993)
        self.assertEqual(json.loads(self.detail("measurement", "measurement-a")["detail_json"])["start"]["position"], 9007199254740993)

    def test_large_measurement_interval_pages_preserve_order_bytes_scope_and_membership(self):
        self.execution("执行")
        identity = "measurement-a"

        def read(**options):
            return self.detail("measurement", identity, page_execution_uses=True, **options)

        self.assertEqual(read(), self.detail("measurement", identity))
        template = '{"execution_id":"执行","start":{"position":%d,"wall_time":1.00000000000000000001}}'
        entries = [template % (9007199254740993 + n) for n in range(805)]
        with database(self.store) as db, transaction(db):
            db.executemany("INSERT INTO evaluation_execution_uses VALUES (?,?,'执行',?)",
                           [(identity, n, entry) for n, entry in enumerate(entries)])
        self.assertEqual(self.detail("measurement", identity)["status"], "too_large")
        page = read()
        self.assertEqual(page["status"], "paged")
        self.assertEqual(page["use_count"], 100)
        self.assertNotIn("execution_use", json.loads(page["summary_json"]))
        self.assertIn("9007199254740993", page["summary_json"])
        cursor = page["next_cursor"]
        self.edit("INSERT INTO evaluation_execution_uses VALUES (?,?,'执行',?)", (identity, len(entries), template % 1))
        collected = []
        while True:
            self.assertEqual(page["total_uses"], len(entries))
            self.assertEqual(page["first_use"], len(collected) + 1)
            self.assertEqual(len(json.loads(page["uses_json"])), page["use_count"])
            collected.extend(page["uses_json"][1:-1].split(",\n"))
            if not page["next_cursor"]:
                break
            page = read(cursor=page["next_cursor"])
        self.assertEqual(collected, entries)
        self.assertEqual(read()["total_uses"], len(entries) + 1)
        self.measurement("same-run")
        for run, target in [("a", "same-run"), ("b", "measurement-b")]:
            with self.assertRaisesRegex(ValueError, "Invalid cursor"):
                self.detail("measurement", target, run, cursor=cursor, page_execution_uses=True)
        with self.assertRaisesRegex(ValueError, "Unknown activity"):
            self.detail("measurement", identity, "b", page_execution_uses=True)
        for options in ({"cursor": "bad"}, {"cursor": cursor, "max_bytes": 1000}):
            with self.assertRaisesRegex(ValueError, "Invalid cursor"):
                read(**options)
        with self.assertRaises(ValueError):
            self.detail("execution", "执行", page_execution_uses=True)
        with self.assertRaises(ValueError):
            self.detail("measurement", identity, cursor=cursor)
        limit = len((page["summary_json"] + "[" + entries[0] + "]").encode())
        self.assertEqual(read(max_bytes=limit)["use_count"], 1)
        self.assertEqual(read(max_bytes=limit - 1)["status"], "too_large")
        self.assertEqual(read(max_bytes=10)["status"], "too_large")
        self.edit("DELETE FROM evaluation_execution_uses WHERE ordinal>=100")
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            read(cursor=cursor)

    def test_measurement_pages_bound_inline_intervals_without_upgrading_the_ledger(self):
        with self.legacy_writer(18):
            raw = '{"execution_id":"执行","start":{"position":9007199254740993,"wall_time":1.0000000000000001}}'
            self.edit("UPDATE evaluation_measurements SET execution_use_json=? WHERE measurement_id='measurement-a'",
                      ("[" + ",".join([raw] * 801) + "]",))
        self.assertEqual(self.detail("measurement", "measurement-a")["status"], "too_large")
        page = self.detail("measurement", "measurement-a", page_execution_uses=True)
        self.assertEqual(page["status"], "paged")
        self.assertIn(raw, page["uses_json"])
        self.assertEqual(page["total_uses"], 801)
        second = self.detail("measurement", "measurement-a", page_execution_uses=True, cursor=page["next_cursor"])
        self.assertEqual(second["first_use"], 101)
        with read_database(self.store) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 18)

    def test_inline_measurement_pages_reject_non_object_intervals(self):
        with self.legacy_writer(18):
            for entry in ("broken text", 42, True, None, []):
                self.edit("UPDATE evaluation_measurements SET execution_use_json=? WHERE measurement_id='measurement-a'",
                          (json.dumps([entry, {"large": "a" * 500}]),))
                with self.assertRaisesRegex(ValueError, "Invalid saved measurement"):
                    self.detail("measurement", "measurement-a", page_execution_uses=True, max_bytes=400)

    def test_pages_complete_stable_and_scope_bound(self):
        for kind in ("call", "execution", "measurement"):
            for i in range(7):
                getattr(self, kind)(f"{kind}-{i}")
            first = self.page(kind, limit=2)
            cursor = first["page"]["next_cursor"]
            for run, other_kind in (("b", kind), ("a", "measurement" if kind != "measurement" else "call")):
                with self.assertRaisesRegex(ValueError, "Invalid cursor"):
                    self.page(other_kind, run=run, cursor=cursor)
            ids = [item["id"] for item in first["page"]["items"]]
            if kind != "execution":
                getattr(self, kind)(f"{kind}-inserted")
            while cursor:
                page = self.page(kind, limit=2, cursor=cursor)["page"]
                ids.extend(item["id"] for item in page["items"])
                cursor = page["next_cursor"]
            expected = [f"{kind}-{i}" for i in reversed(range(7))]
            if kind == "measurement":
                expected += ["measurement-a"]
            self.assertEqual(ids, expected)

    def test_wrong_owner_definition_and_inconsistent_call_are_not_exposed(self):
        self.call("foreign", "b")
        self.call("inconsistent", actor_run="b")
        self.execution("foreign", owners=("b",))
        for kind, identity in (("call", "foreign"), ("call", "inconsistent"), ("execution", "foreign"),
                               ("measurement", "measurement-b")):
            with self.assertRaisesRegex(ValueError, "Unknown activity"):
                self.detail(kind, identity)
        self.assertEqual(self.page("call")["page"]["items"], [])
        other = register_definition(self.store, self.document, artifact_id="other")["ref"]
        with self.assertRaisesRegex(ValueError, "fixed version"):
            evaluation_activity_page(self.store, other, "a", kind="call")
        self.execution("bad-call-link", links=[{"kind": "call", "id": "inconsistent"}])
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            self.page("execution")

    def test_recursive_shared_and_cause_ownership_ignore_native_id(self):
        self.execution("foreign", owners=("b",))
        self.execution("own", links=[{"kind": "program_run", "id": self.actors["a"]}])
        self.call("owned-call")
        self.execution("shared", links=[{"kind": "execution", "id": "foreign"}, {"kind": "call", "id": "owned-call"}])
        self.execution("nested", links=[{"kind": "execution", "id": "shared"}])
        self.execution("cause", links=[], cause="request-a")
        items = {row["id"]: row for row in self.page("execution")["page"]["items"]}
        self.assertEqual(set(items), {"own", "shared", "nested", "cause"})
        self.assertFalse(items["own"]["shared"])
        self.assertTrue(items["nested"]["shared"])
        for identity in ("shared", "nested"):
            for run in ("a", "b"):
                detail = self.detail("execution", identity, run)
                self.assertEqual(detail["status"], "scope_limited")
                self.assertNotIn("detail_json", detail)
        self.assertEqual(self.detail("execution", "own")["status"], "available")

    def test_links_appended_and_nested_owner_changes_invalidate_cursor(self):
        self.execution("first")
        self.execution("second", links=[{"kind": "execution", "id": "first"}])
        cursor = self.page("execution", limit=1)["page"]["next_cursor"]
        self.edit("UPDATE evaluation_executions SET links_json=? WHERE execution_id='first'",
                  (encode([{"kind": "evaluation_run", "id": "a"}, {"kind": "evaluation_run", "id": "b"}]),))
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            self.page("execution", cursor=cursor)
        self.assertTrue(all(row["shared"] for row in self.page("execution")["page"]["items"]))

    def test_large_ledger_paginates_direct_and_linked_executions_after_backfill(self):
        with self.legacy_writer(23):
            links = encode([{"kind": "evaluation_run", "id": "a"}, {"kind": "measurement", "id": "measurement-a"}])
            self.edit("""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<4100)
                INSERT INTO evaluation_executions(execution_id,backend_id,submission_id,backend_binding_json,
                    backend_description_json,input_blob,prepared_json,request_blob,request_digest,versions_json,
                    state_json,result_json,links_json,cause_journal_id,created_at,updated_at)
                SELECT 'large-' || i,'backend','large-' || i,'{}','{}',?,'{}',?,'digest','[]',
                    '{"status":"submitted","uncertainty":true}','{"status":"pending"}',?,'request-a',3,4 FROM seq""",
                (self.blob, self.blob, links))
        self.assertEqual(self.page("execution")["status"], "query_too_large")
        self.execution("foreign", owners=("b",))  # The writer upgrades the existing ledger.
        self.execution("linked", links=[{"kind": "execution", "id": "large-4100"},
                                         {"kind": "execution", "id": "foreign"}])

        def ids(page):
            return [item["id"] for item in page["items"]]

        original_load = activity._ExecutionGraph._load
        loads = []

        def capture(graph, roots):
            loads.append(roots)
            return original_load(graph, roots)

        with patch.object(activity._ExecutionGraph, "_load", capture):
            first = self.page("execution", limit=2)["page"]
            self.assertEqual(ids(first), ["linked", "large-4100"])
            self.assertTrue(first["items"][0]["shared"])
            self.assertEqual(self.detail("execution", "linked")["status"], "scope_limited")
            self.assertEqual(self.detail("execution", "large-1")["status"], "available")
            self.execution("appended")
            second = self.page("execution", limit=2, cursor=first["next_cursor"])["page"]
            self.assertEqual(ids(second), ["large-4099", "large-4098"])
            self.assertEqual(ids(self.page("execution", limit=1)["page"]), ["appended"])
            with self.assertRaisesRegex(ValueError, "Unknown activity"):
                self.detail("execution", "foreign")
        self.assertTrue(all(roots is not None and len(roots) <= 4 for roots in loads), loads)

        self.edit("UPDATE evaluation_executions SET links_json=? WHERE execution_id='linked'",
                  (encode([{"kind": "execution", "id": "large-4100"}]),))
        with self.assertRaisesRegex(ValueError, "Invalid cursor"):
            self.page("execution", cursor=second["next_cursor"])
        self.assertEqual(self.detail("execution", "linked")["status"], "available")
        self.edit("UPDATE evaluation_executions SET cause_journal_id='request-b' WHERE execution_id='appended'")
        with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
            self.page("execution")
        with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
            self.detail("execution", "appended")

    def test_overlong_metadata_is_null_never_truncated(self):
        long = "界" * 1400
        self.call(long)
        self.execution(long)
        self.edit("UPDATE evaluation_calls SET operation=?", (long,))
        for kind in ("call", "execution"):
            row = self.page(kind)["page"]["items"][0]
            self.assertIsNone(row["id"])
            self.assertIsNone(row["submission_id"])
            self.assertIn("id", row["metadata_unavailable"])
            self.assertNotIn(long, json.dumps(row, ensure_ascii=False))
        self.assertIsNone(self.page("call")["page"]["items"][0]["operation"])

    def test_sql_gates_oversized_state_before_python_json_decode(self):
        self.call("call")
        self.execution("execution")
        huge = encode({"status": "running", "padding": "x" * (512 * 1024)})
        self.edit("UPDATE evaluation_calls SET state_json=?", (huge,))
        self.edit("UPDATE evaluation_executions SET state_json=?,result_json=?", (huge, huge))
        original = json.loads

        def guarded(value, *args, **kwargs):
            self.assertLess(len(value), 512 * 1024)
            return original(value, *args, **kwargs)

        with patch.object(activity.json, "loads", side_effect=guarded):
            for kind in ("call", "execution"):
                row = self.page(kind)["page"]["items"][0]
                self.assertIsNone(row["status"])
                self.assertIn("status", row["metadata_unavailable"])
                detail = self.detail(kind, kind)
                self.assertEqual(detail["status"], "too_large")
                self.assertNotIn("detail_json", detail)

    def test_detail_budget_includes_wrapper_and_combined_fields(self):
        self.execution("execution")
        raw = self.detail("execution", "execution")["detail_json"]
        length = len(raw.encode("utf-8"))
        self.assertEqual(self.detail("execution", "execution", max_bytes=length)["status"], "available")
        self.assertEqual(self.detail("execution", "execution", max_bytes=length - 1)["status"], "too_large")
        self.edit("UPDATE evaluation_executions SET state_json=?,result_json=?", (encode({"x": "a" * 40000}), encode({"x": "b" * 40000})))
        self.assertEqual(self.detail("execution", "execution")["status"], "too_large")
        self.assertEqual(self.detail("execution", "execution", max_bytes=256 * 1024)["status"], "available")

    def test_graph_budgets_do_not_return_incomplete_metadata(self):
        self.execution("first")
        self.execution("second", links=[{"kind": "execution", "id": "first"}])
        for constant, budget in (("_GRAPH_NODES", 1), ("_GRAPH_LINKS", 1), ("_GRAPH_BYTES", 10),
                                 ("_GRAPH_STEPS", 1), ("_GRAPH_DEPTH", 0)):
            with self.subTest(budget=constant), patch.object(activity, constant, budget):
                self.assertEqual(self.page("execution"), {"status": "query_too_large", "evaluation_version": self.version,
                                 "evaluation_run_id": "a", "kind": "execution"})
                self.assertEqual(self.detail("execution", "second"), {"status": "query_too_large", "evaluation_version": self.version,
                                 "evaluation_run_id": "a", "kind": "execution", "id": "second"})

    def test_oversized_links_rejected_before_loading_or_parsing(self):
        self.execution("execution")
        self.edit("UPDATE evaluation_executions SET links_json=?", (encode([{"kind": "execution", "id": "x" * (4 * 1024 * 1024)}]),))
        original = json.loads

        def guarded(value, *args, **kwargs):
            self.assertLess(len(value), 4 * 1024 * 1024)
            return original(value, *args, **kwargs)

        with patch.object(activity.json, "loads", side_effect=guarded):
            self.assertEqual(self.page("execution")["status"], "query_too_large")
            self.assertEqual(self.detail("execution", "execution")["status"], "query_too_large")

    def test_cause_actor_disagreement_and_explicit_owner_conflict_fail_closed(self):
        self.execution("execution", links=[], cause="request-a")
        self.edit("UPDATE evaluation_requests SET actor_run_id=? WHERE journal_id='request-a'", (self.actors["b"],))
        with self.assertRaisesRegex(ValueError, "cause owner"):
            self.detail("execution", "execution")
        self.edit("UPDATE evaluation_requests SET actor_run_id=? WHERE journal_id='request-a'", (self.actors["a"],))
        self.edit("UPDATE evaluation_executions SET links_json=?", (encode([{"kind": "evaluation_run", "id": "b"}]),))
        with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
            self.page("execution")

    def test_cause_must_agree_with_direct_and_recursive_links(self):
        self.execution("other", links=[{"kind": "measurement", "id": "measurement-b"}])
        self.execution("execution", links=[{"kind": "measurement", "id": "measurement-b"}], cause="request-a")
        for links in ([{"kind": "measurement", "id": "measurement-b"}], [{"kind": "execution", "id": "other"}]):
            self.edit("UPDATE evaluation_executions SET links_json=? WHERE execution_id='execution'", (encode(links),))
            for run in ("a", "b"):
                with self.subTest(links=links, run=run):
                    with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
                        self.page("execution", run=run)
                    with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
                        self.detail("execution", "execution", run=run)

    def test_cause_can_belong_to_one_of_multiple_linked_owners(self):
        self.execution("shared", links=[{"kind": "measurement", "id": "measurement-a"},
                                         {"kind": "measurement", "id": "measurement-b"}], cause="request-a")
        self.execution("nested", links=[{"kind": "execution", "id": "shared"}], cause="request-b")
        self.execution("cause-only", links=[], cause="request-a")
        self.execution("cause-linked", links=[{"kind": "execution", "id": "cause-only"}], cause="request-a")
        for run in ("a", "b"):
            for identity in ("shared", "nested"):
                with self.subTest(run=run, identity=identity):
                    self.assertEqual(self.detail("execution", identity, run=run)["status"], "scope_limited")
        for identity in ("cause-only", "cause-linked"):
            self.assertEqual(self.detail("execution", identity)["status"], "available")

    def test_cycle_cannot_use_own_cause_to_validate_its_linked_owner(self):
        self.execution("first", links=[{"kind": "measurement", "id": "measurement-b"}], cause="request-a")
        self.execution("second", links=[{"kind": "execution", "id": "first"}])
        self.edit("UPDATE evaluation_executions SET links_json=? WHERE execution_id='first'",
                  (encode([{"kind": "measurement", "id": "measurement-b"}, {"kind": "execution", "id": "second"}]),))
        with self.assertRaisesRegex(ValueError, "different Evaluation owners"):
            self.page("execution")

    def test_oversized_detail_never_selects_raw_json(self):
        self.execution("execution")
        self.edit("UPDATE evaluation_executions SET result_json=?", (encode({"padding": "x" * 70000}),))
        statements = []

        @contextmanager
        def observed(store):
            with read_database(store) as db:
                db.set_trace_callback(statements.append)
                yield db

        with patch.object(activity, "read_database", observed):
            self.assertEqual(self.detail("execution", "execution")["status"], "too_large")
        self.assertFalse(any(sql.startswith("SELECT state_json,result_json,links_json,cause_journal_id") for sql in statements))

    def test_cycles_resolve_all_owners_and_remain_bounded(self):
        self.execution("first", links=[{"kind": "measurement", "id": "measurement-a"}])
        self.execution("second", links=[{"kind": "execution", "id": "first"}, {"kind": "measurement", "id": "measurement-b"}])
        self.edit("UPDATE evaluation_executions SET links_json=? WHERE execution_id='first'",
                  (encode([{"kind": "measurement", "id": "measurement-a"}, {"kind": "execution", "id": "second"}]),))
        self.assertTrue(all(row["shared"] for row in self.page("execution")["page"]["items"]))
        self.assertEqual(self.detail("execution", "first")["status"], "scope_limited")

    def test_snapshot_validates_owner_before_concurrent_change(self):
        self.call("call")

        @contextmanager
        def concurrent(store):
            with read_database(store) as db:
                db.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()
                self.edit("UPDATE evaluation_calls SET actor_run_id=?", (self.actors["b"],))
                yield db

        with patch.object(activity, "read_database", concurrent):
            self.assertEqual(self.detail("call", "call")["status"], "available")
        with self.assertRaisesRegex(ValueError, "Unknown activity"):
            self.detail("call", "call")

    def test_ledger_bytes_unchanged_and_sensitive_columns_never_selected(self):
        self.call("call")
        self.execution("execution")
        path = self.store / "experiments.sqlite3"
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        statements = []

        @contextmanager
        def observed(store):
            with read_database(store) as db:
                db.set_trace_callback(statements.append)
                yield db

        with patch.object(activity, "read_database", observed), patch("subprocess.Popen", side_effect=AssertionError("No execution")):
            for kind, identity in (("call", "call"), ("execution", "execution"), ("measurement", "measurement-a")):
                self.page(kind)
                self.detail(kind, identity)
        self.assertEqual(before, hashlib.sha256(path.read_bytes()).hexdigest())
        selects = [sql.lower() for sql in statements if sql.lstrip().lower().startswith("select")]
        for sql in selects:
            for forbidden in ("backend_binding_json", "backend_description_json", "prepared_json", "input_blob", "request_blob", "arguments_blob"):
                self.assertNotIn(forbidden, sql)

    def test_invalid_options_and_cursor(self):
        self.call("first")
        self.call("second")
        cursor = self.page("call", limit=1)["page"]["next_cursor"]
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        value["last"] = 999
        invalid_cursor = base64.urlsafe_b64encode(encode(value).encode()).decode()
        for cursor in (False, "", "?", "x" * 4097, invalid_cursor):
            with self.assertRaises(ValueError):
                self.page("call", cursor=cursor)
        for kind in (None, [], "calls"):
            with self.assertRaises(ValueError):
                self.page(kind)
        for limit in (False, 0, 101, 1.5):
            with self.assertRaises(ValueError):
                self.page("call", limit=limit)
        for maximum in (True, 0, 256 * 1024 + 1):
            with self.assertRaises(ValueError):
                self.detail("call", "first", max_bytes=maximum)


if __name__ == "__main__":
    unittest.main()
