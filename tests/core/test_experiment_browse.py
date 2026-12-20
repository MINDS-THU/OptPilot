"""Bounded browsing contracts: insertion-stable cursors, coverage and projections."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from optpilot import experiment, experiment_resources as resources
from optpilot._experiment_store import database, encode, transaction
from optpilot import _experiment_browse as browse

_spec = importlib.util.spec_from_file_location(
    "query_benchmark", Path(__file__).resolve().parents[2] / "scripts/benchmark_queries.py"
)
benchmark = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(benchmark)


class ExperimentBrowseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "records"
        benchmark.seed(self.store, 12, 4)

    def test_history_keyset_is_stable_under_inserts_and_identical_timestamps(self):
        first = experiment.history(self.store, limit=5)
        self.assertEqual([r["id"] for r in first["runs"]], [f"run-{i:06}" for i in range(11, 6, -1)])
        with database(self.store) as db, transaction(db):
            db.execute(
                "INSERT INTO runs(id,review,state,created) VALUES ('run-new','review-000000','queued','2000-01-01')"
            )
        seen = [r["id"] for r in first["runs"]]
        cursor = first["nextCursor"]
        while cursor:
            page = experiment.history(self.store, limit=5, cursor=cursor)
            seen.extend(r["id"] for r in page["runs"])
            cursor = page["nextCursor"]
        self.assertEqual(seen, [f"run-{i:06}" for i in range(11, -1, -1)])
        self.assertEqual(len(experiment.history(self.store, limit=100)["runs"]), 13)

    def test_cursor_scope_and_limits_are_rejected_before_querying(self):
        cursor = experiment.history(self.store, limit=1)["nextCursor"]
        for bad in ["", "not-base64", True, 4]:
            with self.subTest(cursor=bad), self.assertRaises(ValueError):
                experiment.history(self.store, cursor=bad)
        with self.assertRaises(ValueError):
            experiment.history(self.root / "other", cursor=cursor)
        with self.assertRaises(ValueError):
            experiment.graph_page(self.store, cursor=cursor, focus_run="run-000000")
        for limit in [0, -1, 101, True, 1.5]:
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                experiment.history(self.store, limit=limit)

    def test_filtered_active_history_retains_older_runs_and_binds_cursor(self):
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE runs SET state='waiting' WHERE id IN ('run-000000','run-000001')")
        page = experiment.history(self.store, states=["queued", "running", "waiting"], limit=1)
        self.assertEqual(page["runs"][0]["id"], "run-000001")
        next_page = experiment.history(
            self.store, states=["waiting", "running", "queued"], limit=1, cursor=page["nextCursor"]
        )
        self.assertEqual(next_page["runs"][0]["id"], "run-000000")
        with self.assertRaises(ValueError):
            experiment.history(self.store, states=["succeeded"], cursor=page["nextCursor"])
        with self.assertRaises(ValueError):
            experiment.history(self.store, states=["unknown"])

    def test_graph_is_bounded_and_reports_truncated_membership(self):
        page = experiment.graph_page(self.store, limit=2, max_versions=3)
        self.assertEqual(len(page["runs"]), 2)
        self.assertLessEqual(len(page["versions"]), 3)
        self.assertTrue(page["page"]["truncated"])
        self.assertTrue(page["page"]["hasMore"])
        ids = {v["id"] for v in page["versions"]}
        for version in page["versions"]:
            self.assertTrue(set(version["dependencies"]) <= ids)
        for run in page["runs"]:
            self.assertTrue(set(run["usedVersionIds"]) <= ids)
        self.assertNotIn("synthetic retained evidence", json.dumps(page))

    def test_focus_returns_historical_run_and_dependency_neighbors(self):
        page = experiment.graph_page(self.store, focus_version="candidate-000001")
        self.assertEqual([r["id"] for r in page["runs"]], ["run-000001"])
        self.assertIn("candidate-000001", {v["id"] for v in page["versions"]})
        self.assertIn("task", {v["id"] for v in page["versions"]})
        self.assertEqual(page["runs"][0]["summary"]["states"]["succeeded"], 4)
        old = experiment.graph(self.store)
        full = next(r for r in old["runs"] if r["id"] == "run-000001")
        bounded = page["runs"][0]
        self.assertEqual(bounded["summary"]["aggregates"], full["summary"]["aggregates"])
        self.assertEqual(
            experiment.graph_page(self.store, focus_run="run-000000")["runs"][0]["id"], "run-000000"
        )
        with self.assertRaisesRegex(ValueError, "Unknown"):
            experiment.graph_page(self.store, focus_version="missing")

    def test_provenance_lookup_does_not_use_clipped_graph_membership(self):
        graph = experiment.graph_page(self.store, focus_run="run-000000", max_versions=1)
        self.assertNotIn("task", graph["runs"][0]["usedVersionIds"])
        exact = experiment.run_references(
            self.store, ["run-000000", "run-000001", "missing"], version_id="task"
        )
        self.assertEqual(len(exact["runs"]), 2)
        self.assertEqual(
            exact["runs"][0], {"id": "run-000000", "reviewId": "review-000000", "usedVersionIds": ["task"]}
        )
        candidate = experiment.run_references(
            self.store, ["run-000000", "run-000001"], version_id="candidate-000000"
        )
        self.assertEqual(candidate["runs"][0]["usedVersionIds"], ["candidate-000000"])
        self.assertEqual(candidate["runs"][1]["usedVersionIds"], [])
        with self.assertRaises(ValueError):
            experiment.run_references(self.store, ["run-000000"] * 101, version_id="task")

    def test_version_pages_reach_older_unexecuted_artifacts(self):
        with database(self.store) as db, transaction(db):
            for revision in range(1, 1102):
                spec = encode(
                    {
                        "id": "unexecuted",
                        "kind": "candidate",
                        "name": "Saved draft",
                        "dependencies": [],
                        "fileRefs": {},
                    }
                )
                db.execute(
                    "INSERT INTO versions(id,artifact,revision,spec) VALUES (?,?,?,?)",
                    (f"unexecuted-{revision}", "unexecuted", revision, spec),
                )
        seen, cursor = [], None
        while True:
            page = experiment.version_page(self.store, limit=100, cursor=cursor)
            seen.extend(v["id"] for v in page["versions"])
            if not page["hasMore"]:
                break
            cursor = page["nextCursor"]
        self.assertEqual(seen[0], "unexecuted-1101")
        self.assertIn("unexecuted-1", seen)
        self.assertEqual(len(seen), len(set(seen)))
        with database(self.store) as db, transaction(db):
            db.execute(
                "UPDATE versions SET spec=json_set(spec,'$.dependencies',json(?)) WHERE id='unexecuted-1101'",
                (json.dumps(["task"] * 1001),),
            )
        page = experiment.version_page(self.store, limit=1)
        self.assertTrue(page["truncated"])
        self.assertEqual(len(page["versions"][0]["dependencies"]), 1000)
        if hasattr(sqlite3.Connection, "setlimit"):

            @contextmanager
            def limited(store):
                with database(store) as db:
                    db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
                    yield db

            with patch.object(browse, "database", limited):
                self.assertEqual(len(experiment.graph_page(self.store, max_versions=1000)["versions"]), 1000)

    def test_trial_pages_hide_logs_and_evidence_but_keep_zero_and_replay(self):
        with database(self.store) as db, transaction(db):
            db.execute("INSERT INTO trial_replays VALUES ('run-000000-trial-000000','trace','digest',X'00')")
        page = experiment.trial_page(self.store, "run-000000", limit=2)
        self.assertEqual(page["trials"][0]["metrics"]["score"], 0)
        self.assertTrue(page["trials"][0]["replay"])
        self.assertEqual(page["trials"][0]["attemptCount"], 1)
        self.assertNotIn("evidence", page["trials"][0])
        self.assertEqual(page["trials"][0]["attempts"], [])
        next_page = experiment.trial_page(self.store, "run-000000", limit=2, cursor=page["nextCursor"])
        self.assertFalse(next_page["hasMore"])
        self.assertFalse({r["id"] for r in page["trials"]} & {r["id"] for r in next_page["trials"]})
        with self.assertRaises(ValueError):
            experiment.trial_page(self.store, "run-000001", cursor=page["nextCursor"])
        rich = experiment.trial_page(self.store, "run-000000", include_evidence=True)
        self.assertEqual(rich["trials"][0]["evidence"]["note"], "synthetic retained evidence")
        with database(self.store) as db, transaction(db):
            db.execute(
                "UPDATE trials SET spec=json_set(spec,'$.evidence',?) WHERE id='run-000000-trial-000000'",
                ("x" * 100000,),
            )
        oversized = experiment.trial_page(self.store, "run-000000", include_evidence=True)
        self.assertEqual(oversized["trials"][0]["evidenceUnavailable"], "too-large")

    def test_summary_binary_metrics_require_all_samples_to_be_binary(self):
        with database(self.store) as db, transaction(db):
            db.execute(
                "UPDATE trials SET spec=json_set(spec,'$.metrics.score',CASE WHEN id LIKE '%000001' OR id LIKE '%000003' THEN 1 ELSE 0 END) WHERE run='run-000000'"
            )
        result = experiment.summary(self.store, "run-000000")
        self.assertNotIn("trials", result)
        self.assertNotIn("generations", result)
        self.assertEqual(result["aggregates"][0]["metrics"]["score"]["binarySuccesses"], 2)
        with database(self.store) as db, transaction(db):
            db.execute(
                "UPDATE trials SET spec=json_set(spec,'$.metrics.score',0.5) WHERE id='run-000000-trial-000000'"
            )
        self.assertNotIn(
            "binarySuccesses",
            experiment.summary(self.store, "run-000000")["aggregates"][0]["metrics"]["score"],
        )

    def test_summary_mean_preserves_cancellation_and_finite_large_values(self):
        def scores(values):
            with database(self.store) as db, transaction(db):
                for number, value in enumerate(values):
                    db.execute(
                        "UPDATE trials SET spec=json_set(spec,'$.metrics.score',?) WHERE id=?",
                        (value, f"run-000000-trial-{number:06}"),
                    )
            return experiment.summary(self.store, "run-000000")["aggregates"][0]["metrics"]["score"]["mean"]

        self.assertEqual(scores([1e16, 1.0, -1e16, 0.0]), 0.25)
        self.assertEqual(scores([1e308, 1e308, 1e308, 1e308]), 1e308)

    def test_selected_evidence_checks_run_identity_and_byte_budget(self):
        result = experiment.trial_evidence(self.store, "run-000000", "run-000000-trial-000000")
        self.assertEqual(result["trial"]["evidence"]["note"], "synthetic retained evidence")
        with self.assertRaisesRegex(ValueError, "Unknown trial"):
            experiment.trial_evidence(self.store, "run-000001", "run-000000-trial-000000")
        limited = experiment.trial_evidence(self.store, "run-000000", "run-000000-trial-000000", max_bytes=10)
        self.assertEqual(limited["unavailable"], "too-large")
        self.assertNotIn("trial", limited)

    def test_selected_chart_payload_checks_run_identity_and_has_its_own_byte_budget(self):
        run_id = "run-000000"
        trial_id = "run-000000-trial-000000"
        identity = {"runId": run_id, "trialId": trial_id}
        self.assertEqual(experiment.trial_charts(self.store, run_id, trial_id), identity)
        with self.assertRaisesRegex(ValueError, "Unknown trial"):
            experiment.trial_charts(self.store, "run-000001", trial_id)
        with database(self.store) as db, transaction(db):
            # A Unicode payload can exceed the byte limit even with fewer than 24 Ki characters.
            chart_data = {"format": "optpilot.chart-data.v1", "charts": ["数" * 9000]}
            db.execute("UPDATE trials SET spec=json_set(spec,'$.evidence.optpilotCharts',json(?)) WHERE id=?",
                       (encode(chart_data), trial_id))
        self.assertEqual(experiment.trial_charts(self.store, run_id, trial_id),
                         dict(identity, unavailable="too-large"))

    def test_trial_filters_query_the_whole_run_not_only_a_loaded_page(self):
        with database(self.store) as db, transaction(db):
            db.execute(
                "UPDATE trials SET spec=json_set(spec,'$.state','failed') WHERE id='run-000000-trial-000003'"
            )
        page = experiment.trial_page(self.store, "run-000000", limit=1, states=["failed", "cancelled"])
        self.assertEqual([t["id"] for t in page["trials"]], ["run-000000-trial-000003"])
        self.assertFalse(page["hasMore"])
        self.assertEqual(
            experiment.trial_page(self.store, "run-000000", candidate_version_id="other")["trials"], []
        )
        self.assertEqual(
            len(
                experiment.trial_page(self.store, "run-000000", candidate_version_id="candidate-000000")[
                    "trials"
                ]
            ),
            4,
        )

    def test_generation_history_is_paged_and_oversized_inputs_are_explicit(self):
        with database(self.store) as db, transaction(db):
            for number in range(25):
                item = {
                    "id": f"g-{number}",
                    "state": "succeeded",
                    "generatorVersionId": "generator",
                    "candidateVersionIds": [],
                    "input": {"feedback": "x" * (100000 if number == 0 else 10)},
                }
                db.execute("INSERT INTO generations VALUES (?,'run-000000',?)", (item["id"], encode(item)))
        page = experiment.generation_page(self.store, "run-000000")
        self.assertEqual(len(page["generations"]), 20)
        self.assertTrue(page["hasMore"])
        self.assertEqual(page["generations"][0]["inputUnavailable"], "too-large")
        self.assertNotIn("input", page["generations"][0])
        self.assertEqual(page["generations"][1]["input"], {"feedback": "x" * 10})
        remaining = experiment.generation_page(self.store, "run-000000", cursor=page["nextCursor"])
        self.assertEqual(len(remaining["generations"]), 5)
        self.assertFalse(remaining["hasMore"])
        with self.assertRaises(ValueError):
            experiment.generation_page(self.store, "run-000001", cursor=page["nextCursor"])

    def test_derived_indexes_follow_inserts_updates_and_deletes(self):
        with database(self.store) as db, transaction(db):
            self.assertIn(
                ("task", "environment"), {tuple(r) for r in db.execute("SELECT * FROM version_edges")}
            )
            db.execute(
                "UPDATE versions SET spec=json_set(spec,'$.dependencies',json('[\"task\"]')) WHERE id='candidate-000000'"
            )
            self.assertEqual(
                [tuple(r) for r in db.execute("SELECT * FROM version_edges WHERE source='candidate-000000'")],
                [("candidate-000000", "task")],
            )
            db.execute("DELETE FROM versions WHERE id='candidate-000000'")
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM version_edges WHERE source='candidate-000000'").fetchone()[
                    0
                ],
                0,
            )
            self.assertGreater(
                db.execute("SELECT COUNT(*) FROM review_versions WHERE version='task'").fetchone()[0], 0
            )
            plan = " ".join(
                str(tuple(r))
                for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM runs WHERE (created,id)<(?,?) ORDER BY created DESC,id DESC LIMIT 50",
                    ("2027", "z"),
                )
            )
            self.assertIn("runs_history", plan)

    def test_trial_query_rows_follow_updates_and_removal_without_stale_scores(self):
        with database(self.store) as db, transaction(db):
            db.execute(
                "UPDATE trials SET spec=json_set(spec,'$.state','failed','$.metrics',json('{}'),'$.usedVersionIds',json('[]')) WHERE id='run-000000-trial-000000'"
            )
        changed = experiment.graph_page(self.store, focus_run="run-000000")["runs"][0]
        self.assertEqual(changed["summary"]["states"]["failed"], 1)
        self.assertEqual(changed["summary"]["aggregates"][0]["validTrials"], 3)
        self.assertEqual(changed["summary"]["aggregates"][0]["metrics"]["score"]["count"], 3)
        with database(self.store) as db, transaction(db):
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM query_trial_versions WHERE identity='run-000000-trial-000000'"
                ).fetchone()[0],
                0,
            )
            db.execute("DELETE FROM trials WHERE id='run-000000-trial-000001'")
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM query_trials WHERE identity='run-000000-trial-000001'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(experiment.history(self.store, limit=100)["runs"][-1]["completedTrials"], 3)

    def test_large_ledger_keeps_response_size_bounded(self):
        store = self.root / "large"
        benchmark.seed(store, 1000, 10)
        page = experiment.graph_page(store)
        self.assertEqual(len(page["runs"]), 50)
        self.assertLessEqual(len(page["versions"]), 300)
        self.assertTrue(page["page"]["hasMore"])
        self.assertLess(len(json.dumps(page).encode()), 250000)
        first = experiment.history(store)
        self.assertEqual(first["runs"][0]["id"], "run-000999")
        self.assertEqual(len(experiment.history(store, cursor=first["nextCursor"])["runs"]), 50)

    def test_query_count_does_not_grow_per_run(self):
        counts = []

        @contextmanager
        def traced(store):
            with database(store) as db:
                statements = []
                db.set_trace_callback(statements.append)
                yield db
                counts.append(len(statements))

        with patch.object(browse, "database", traced):
            experiment.graph_page(self.store, limit=1)
            experiment.graph_page(self.store, limit=12)
        self.assertLessEqual(counts[1], counts[0] + 2)
        self.assertLess(counts[1], 25)

    def test_external_summary_coverage_and_trial_pages_are_preserved(self):
        charts = {"format": "optpilot.chart-data.v1", "charts": [{
            "id": "inventory",
            "kind": "line",
            "title": "Remaining inventory",
            "xLabel": "Day",
            "yLabel": "Units",
            "series": [{"label": "On hand", "points": [[0, 9], [1, 6]]}],
        }]}
        evidence = {"raw": "private", "optpilotCharts": charts}
        with database(self.store) as db, transaction(db):
            metadata = {
                "executionOrigin": "import",
                "completedTrials": 1,
                "external": {
                    "source": "external",
                    "jobId": "job",
                    "reportedTrials": 9,
                    "importedTrials": 1,
                    "coverage": "partial",
                },
            }
            db.execute("INSERT INTO external_reports VALUES ('run-000000',?,'{}')", (encode(metadata),))
            trial = {
                "id": "external-one",
                "state": "succeeded",
                "candidateVersionId": "candidate-000000",
                "taskVersionId": "task",
                "instanceVersionId": "instance-000000",
                "metrics": {"score": 0},
                "attempts": [],
                "usedVersionIds": ["candidate-000000", "task"],
                "evidence": evidence,
            }
            db.execute("INSERT INTO external_trials VALUES ('run-000000','external',?)", (encode(trial),))
        run = experiment.graph_page(self.store, focus_run="run-000000")["runs"][0]
        self.assertEqual(run["completedTrials"], 1)
        self.assertEqual(run["external"]["coverage"], "partial")
        self.assertEqual(run["summary"]["observedScope"], {"instances": 1, "candidates": 1})
        page = experiment.trial_page(self.store, "run-000000")
        self.assertEqual([t["id"] for t in page["trials"]], ["external-one"])
        self.assertNotIn("private", json.dumps(page))
        self.assertEqual(
            experiment.trial_evidence(self.store, "run-000000", "external-one")["trial"]["evidence"],
            evidence,
        )
        self.assertEqual(
            experiment.trial_charts(self.store, "run-000000", "external-one"),
            {"runId": "run-000000", "trialId": "external-one", "chartData": charts},
        )


if __name__ == "__main__":
    unittest.main()


class ResourceProjectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "records"
        environment = patch.dict(os.environ, {"OPTPILOT_RESOURCE_STORE": str(self.root / "registry")})
        environment.start()
        self.addCleanup(environment.stop)
        benchmark.seed(self.store, 2, 1)

    def seed_resources(self, *, owners=1, pools=1, unrelated=False):
        with resources._db(write=True) as registry, database(self.store) as project, transaction(project):
            for index in range(pools):
                spec = dict(
                    id=f"pool-{index}",
                    name=f"Pool {index}",
                    capability="solver",
                    mode="capacity",
                    unit="seat",
                    capacity=1000,
                )
                registry.execute("INSERT INTO offers VALUES (?,?,?)", (spec["id"], encode(spec), "now"))
            for index in range(owners):
                owner = f"owner-{index:04}"
                registry.execute("INSERT INTO owners VALUES (?,?,'{}','active',NULL,1)", (owner, "digest"))
                project.execute(
                    "INSERT INTO resource_activities VALUES (?,?,?,?,?,?,1)",
                    (
                        "run-000000",
                        "trial",
                        str(index),
                        owner,
                        encode({"acquired": True, "claims": [{}]}),
                        encode({"elapsedSeconds": 0.01}),
                    ),
                )
                registry.execute(
                    "INSERT INTO durations VALUES (?,?,'history','{}','0.01','succeeded','now')",
                    (owner, "receipt"),
                )
                for pool in range(pools):
                    registry.execute(
                        """INSERT INTO allocations VALUES
                        (?,? ,?,'0.1','{}','history','now','held','0',0)""",
                        (owner, f"claim-{pool}", f"pool-{pool}"),
                    )
            if unrelated:
                registry.execute("INSERT INTO owners VALUES ('unrelated','digest','{}','active',NULL,1)")
                registry.execute("""INSERT INTO allocations VALUES
                    ('unrelated','claim','pool-0','invalid-unrelated-quantity','{}','history','now','held','0',0)""")
                project.execute(
                    "INSERT INTO resource_activities VALUES (?,?,?,?,?,NULL,0)",
                    (
                        "run-000001",
                        "trial",
                        "unrelated",
                        "unrelated",
                        encode({"acquired": True, "claims": [{}]}),
                    ),
                )

    def test_resource_owner_reads_are_scoped_and_batched_with_exact_totals(self):
        self.seed_resources(owners=600, unrelated=True)
        batches = []
        original_db = resources._db

        class Registry:
            def __init__(self, db):
                self.db = db

            def execute(self, sql, args=()):
                if "FROM allocations" in sql or "FROM durations" in sql:
                    scope = json.loads(args[0])
                    batches.append(len(scope))
                    self_test.assertNotIn("unrelated", scope)
                return self.db.execute(sql, args)

        self_test = self

        @contextmanager
        def scoped_registry():
            with original_db() as db:
                yield Registry(db)

        with patch.object(resources, "_db", scoped_registry):
            run = experiment.graph_page(self.store, focus_run="run-000000")["runs"][0]
            summary = experiment.summary(self.store, "run-000000")
        expected = {
            "items": [dict(resourceId="pool-0", name="Pool 0", mode="capacity", unit="seat", held=60)],
            "elapsedSeconds": 6,
        }
        self.assertEqual(run["summary"]["resources"], expected)
        self.assertEqual(summary["summary"]["resources"], expected)
        self.assertEqual(max(batches), 256)
        self.assertIn(88, batches)
        self.assertNotIn("invalid-unrelated", json.dumps(run))

    def test_resource_card_budget_marks_truncation_without_partial_visible_quantities(self):
        self.seed_resources(owners=2, pools=101)
        full = experiment.graph(self.store)["runs"]
        expected = next(run for run in full if run["id"] == "run-000000")["summary"]["resources"]
        self.assertEqual(len(expected["items"]), 101)
        page = experiment.graph_page(self.store, focus_run="run-000000")
        run = page["runs"][0]
        usage = run["summary"]["resources"]
        self.assertEqual(len(usage["items"]), 100)
        self.assertTrue(all(item["held"] == 0.2 for item in usage["items"]))
        self.assertTrue(usage["truncated"])
        self.assertTrue(usage["unavailable"])
        self.assertTrue(run["projectionTruncated"])
        self.assertTrue(page["page"]["truncated"])
        self.assertEqual(experiment.summary(self.store, run["id"])["summary"]["resources"], usage)
