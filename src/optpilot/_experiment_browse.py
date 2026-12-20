"""Bounded, snapshot-consistent browsing projections for the active ledger.

Cursors freeze insertion membership, not mutable execution state. Every page is
read in one SQLite transaction; new runs/trials appear on a fresh first page.
Full fidelity export remains available through experiment.graph/detail.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from ._experiment_store import (
    LEGACY_VERSION_FILTER,
    database,
    derivation_info,
    get_run,
    version_info,
    version_row,
)

STATES = ("queued", "running", "succeeded", "failed", "cancelled")
MEMBERS = (
    "candidateVersionIds",
    "taskVersionIds",
    "environmentVersionIds",
    "instanceVersionIds",
    "suiteVersionIds",
    "usedVersionIds",
)
SCALARS = (
    "title",
    "runner",
    "metric",
    "direction",
    "repetitions",
    "plannedTrials",
    "seed",
    "retries",
    "timeoutSeconds",
    "generatorVersionId",
    "generationBudget",
    "sshTarget",
)


class _ExactMean:
    """Sum binary numeric values exactly, without retaining every sample.

    Float denominators are powers of two, so only the largest denominator is
    needed. This preserves cancellation and avoids SQLite AVG's intermediate
    floating overflow for otherwise finite metric values.
    """

    def __init__(self):
        self.total, self.scale, self.count = 0, 1, 0

    def step(self, value):
        numerator, denominator = value.as_integer_ratio()
        if denominator > self.scale:
            self.total *= denominator // self.scale
            self.scale = denominator
        self.total += numerator * (self.scale // denominator)
        self.count += 1

    def finalize(self):
        return self.total / (self.scale * self.count) if self.count else None


def _limit(value, maximum, name="limit"):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}.")
    return value


def _scope(store, kind, focus=None):
    return hashlib.sha256(json.dumps([str(Path(store).resolve()), kind, focus]).encode()).hexdigest()


def _decode(cursor, scope):
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or len(cursor) > 4096:
            raise ValueError()
        value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        if (
            not isinstance(value, dict)
            or set(value) != {"v", "scope", "watermark", "last"}
            or value["v"] != 1
            or value["scope"] != scope
            or type(value["watermark"]) is not int
            or not 0 <= value["watermark"] <= 2**63 - 1
        ):
            raise ValueError()
        return value
    except (ValueError, TypeError, UnicodeError) as error:
        raise ValueError("Invalid cursor for this query. Refresh the first page.") from error


def _cursor(scope, watermark, last):
    payload = {"v": 1, "scope": scope, "watermark": watermark, "last": last}
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


def _page_rows(db, store, limit, cursor, focus_version=None, focus_run=None, states=None):
    scope = _scope(store, "runs", [focus_version, focus_run, states])
    previous = _decode(cursor, scope)
    watermark = (
        previous["watermark"]
        if previous
        else db.execute("SELECT COALESCE(MAX(rowid),0) FROM runs").fetchone()[0]
    )
    conditions, args = ["r.rowid <= ?"], [watermark]
    if states:
        conditions.append("r.state IN (" + _placeholders(states) + ")")
        args.extend(states)
    if previous:
        last = previous["last"]
        if not isinstance(last, list) or len(last) != 2 or not all(isinstance(v, str) for v in last):
            raise ValueError("Invalid run cursor. Refresh the first page.")
        conditions.append("(r.created,r.id) < (?,?)")
        args.extend(last)
    if focus_run:
        get_run(db, focus_run)
        conditions.append("r.id=?")
        args.append(focus_run)
    if focus_version:
        version_row(db, focus_version)
        conditions.append("""r.id IN (
            SELECT linked.id FROM review_versions rv JOIN runs linked ON linked.review=rv.review WHERE rv.version=?
            UNION SELECT run FROM trials WHERE candidate=?
            UNION SELECT run FROM trials WHERE instance=?
            UNION SELECT run FROM external_bindings WHERE version=?)""")
        args.extend([focus_version] * 4)
    rows = db.execute(
        """SELECT r.*, e.metadata AS external_metadata
        FROM runs r LEFT JOIN external_reports e ON e.run=r.id
        WHERE """
        + " AND ".join(conditions)
        + " ORDER BY r.created DESC,r.id DESC LIMIT ?",
        (*args, limit + 1),
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, {
        "nextCursor": _cursor(scope, watermark, [rows[-1]["created"], rows[-1]["id"]]) if more else None,
        "hasMore": more,
        "limit": limit,
    }


def _placeholders(values):
    return ",".join("?" for _ in values)


def _records_cte(rows):
    managed = [r["id"] for r in rows if not r["external_metadata"]]
    imported = [r["id"] for r in rows if r["external_metadata"]]
    pieces, args = [], []
    for origin, ids in [("managed", managed), ("import", imported)]:
        if ids:
            pieces.append(
                f"SELECT * FROM query_trials WHERE origin='{origin}' AND run IN ({_placeholders(ids)})"
            )
            args.extend(ids)
    return "WITH records AS (" + " UNION ALL ".join(pieces) + ") ", args


def _projections(db, rows, *, details=False, max_refs=300):
    if not rows:
        return [], False
    cte, args = _records_cte(rows)
    review_ids = sorted({row["review"] for row in rows})
    studies = {
        row[0]: json.loads(row[1])
        for row in db.execute(
            f"SELECT id,spec FROM reviews WHERE id IN ({_placeholders(review_ids)})", review_ids
        )
    }
    state_counts = {}
    for run, state, count in db.execute(
        cte + "SELECT run,state,COUNT(*) FROM records GROUP BY run,state", args
    ):
        state_counts.setdefault(run, {})[state] = count
    runs, any_truncated = [], False
    for row in rows:
        study = studies[row["review"]]
        result = {k: study[k] for k in SCALARS if k in study}
        result.update(
            id=row["id"],
            reviewId=row["review"],
            state=row["state"],
            createdAt=row["created"],
            completedTrials=sum(state_counts.get(row["id"], {}).get(s, 0) for s in STATES[2:]),
            executionOrigin="managed",
        )
        for column, field in [("finished", "finishedAt"), ("error", "error")]:
            if row[column]:
                result[field] = row[column][:4000]
        if row["external_metadata"]:
            metadata = json.loads(row["external_metadata"])
            # Retain coverage/origin, never raw report data or logs.
            result.update(
                {
                    k: metadata[k]
                    for k in ("executionOrigin", "external", "plannedTrials", "completedTrials")
                    if k in metadata
                }
            )
        if details:
            clipped = False
            for name in MEMBERS:
                values = study.get(name, []) if name != "usedVersionIds" else []
                result[name] = values[:max_refs]
                clipped |= len(values) > max_refs
            result["summary"] = {
                "states": {state: state_counts.get(row["id"], {}).get(state, 0) for state in STATES},
                "aggregates": [],
                "activeTrials": [],
                "generating": False,
            }
            if clipped:
                result["projectionTruncated"] = True
                any_truncated = True
        runs.append(result)
    if not details:
        return runs, False
    db.create_aggregate("optpilot_mean", 1, _ExactMean)
    by_id = {r["id"]: r for r in runs}
    run_ids = list(by_id)
    for row in db.execute(
        f"""SELECT j.run,j.job_id,json_extract(j.report,'$.reportedTrials'),
        (SELECT COUNT(*) FROM trials t WHERE t.run=j.run AND json_extract(t.spec,'$.externalTrialId') IS NOT NULL)
        FROM harbor_jobs j WHERE j.run IN ({_placeholders(run_ids)})""",
        run_ids,
    ):
        run, job, total, count = row
        by_id[run]["external"] = dict(
            source="Harbor",
            jobId=job,
            reportedTrials=total,
            importedTrials=count,
            coverage="trials" if count == total else "partial" if count else "summary",
        )
    for run, instances, candidates in db.execute(
        cte
        + """SELECT run,COUNT(DISTINCT instance),
        COUNT(DISTINCT candidate) FROM records WHERE origin='import' GROUP BY run""",
        args,
    ):
        if by_id[run]["executionOrigin"] == "import":
            by_id[run]["summary"]["observedScope"] = dict(instances=instances, candidates=candidates)
    # Aggregate in SQLite; evidence/attempt logs never cross the query boundary.
    groups = db.execute(
        cte
        + """SELECT run,candidate,task,COUNT(*),SUM(state='succeeded')
        FROM records GROUP BY 1,2,3 ORDER BY 1,2,3 LIMIT 1001""",
        args,
    ).fetchall()
    aggregates = {}
    for run, candidate, task, count, valid in groups[:1000]:
        item = dict(
            candidateVersionId=candidate, taskVersionId=task, totalTrials=count, validTrials=valid, metrics={}
        )
        aggregates[run, candidate, task] = item
        by_id[run]["summary"]["aggregates"].append(item)
    metrics = db.execute(
        cte
        + """SELECT run,candidate,task,m.key,optpilot_mean(m.value),MIN(m.value),MAX(m.value),COUNT(*),
        CASE WHEN SUM(m.value NOT IN (0,1))=0 THEN SUM(m.value=1) ELSE NULL END
        FROM records,json_each(records.metrics) m
        WHERE state='succeeded' AND m.type IN ('integer','real')
        GROUP BY 1,2,3,4 ORDER BY 1,2,3,4 LIMIT 10001""",
        args,
    ).fetchall()
    for run, candidate, task, metric, average, minimum, maximum, count, successes in metrics[:10000]:
        if item := aggregates.get((run, candidate, task)):
            item["metrics"][metric] = dict(mean=average, min=minimum, max=maximum, count=count)
            if successes is not None:
                item["metrics"][metric]["binarySuccesses"] = successes
    if len(groups) > 1000 or len(metrics) > 10000:
        any_truncated = True
        for run in runs:
            run["projectionTruncated"] = True
    # Each bounded branch seeks the covering membership index and stops after
    # max_refs+1 distinct versions. Joining all trials before deduplication made
    # a single 100k-trial graph needlessly scan/sort every membership edge.
    branches, used_args = [], []
    for row in rows:
        branches.append("""SELECT ? AS run,version FROM (
            SELECT DISTINCT version FROM query_trial_versions WHERE run=? AND origin=? ORDER BY version LIMIT ?)""")
        used_args.extend(
            (row["id"], row["id"], "import" if row["external_metadata"] else "managed", max_refs + 1)
        )
    used = db.execute(" UNION ALL ".join(branches), used_args)
    for run_id, value in used:
        run = by_id[run_id]
        if len(run["usedVersionIds"]) < max_refs:
            run["usedVersionIds"].append(value)
        else:
            run["projectionTruncated"] = any_truncated = True
    for row, run in zip(rows, runs):
        if (
            run["executionOrigin"] != "import"
            and row["generator_used"]
            and run.get("generatorVersionId")
            and run["generatorVersionId"] not in run["usedVersionIds"]
        ):
            if len(run["usedVersionIds"]) < max_refs:
                run["usedVersionIds"].append(run["generatorVersionId"])
            else:
                run["projectionTruncated"] = any_truncated = True
    for row in db.execute(
        f"SELECT DISTINCT run FROM generations WHERE run IN ({_placeholders(run_ids)}) AND json_extract(spec,'$.state')='running'",
        run_ids,
    ):
        by_id[row[0]]["summary"]["generating"] = by_id[row[0]]["state"] == "running"
    active = db.execute(
        cte
        + """, active AS (
        SELECT run,candidate,instance,ROW_NUMBER() OVER (PARTITION BY run ORDER BY identity) AS ordinal
        FROM records WHERE state='running')
        SELECT run,candidate,instance FROM active WHERE ordinal<=3""",
        args,
    )
    for run, candidate, instance in active:
        if len(by_id[run]["summary"]["activeTrials"]) < 3:
            by_id[run]["summary"]["activeTrials"].append(
                dict(candidateVersionId=candidate, instanceVersionId=instance)
            )
    from ._harbor_results import graph_usage
    from .experiment_resources import graph_resources

    # Only this page's runs; no full detail, journal or registry materialization.
    resources = graph_resources(db, run_ids, max_items=100)
    for run in runs:
        usage = resources.get(run["id"], {"items": []})
        run["summary"]["resources"] = usage
        if usage.get("truncated"):
            run["projectionTruncated"] = any_truncated = True
        harbor = graph_usage(db, run)
        if harbor:
            usage["harbor"] = harbor
    return runs, any_truncated


def history(store, *, limit=50, cursor=None, states=None):
    """Newest run cards; stable insertion membership and no evidence payloads."""
    _limit(limit, 100)
    if states is not None:
        if (
            not isinstance(states, (list, tuple))
            or not states
            or any(not isinstance(state, str) or state not in (*STATES, "waiting") for state in states)
        ):
            raise ValueError("states must be a nonempty list of known run states.")
        states = sorted(set(states))
    with database(store) as db:
        db.execute("BEGIN")
        rows, page = _page_rows(db, store, limit, cursor, states=states)
        runs, _ = _projections(db, rows)
        return dict(runs=runs, **page)


def run_references(store, run_ids, *, version_id):
    """Verify exact provenance membership for bounded known run IDs.

    This intentionally requires a target version: a clipped graph membership
    list cannot establish absence, while returning every membership is unbounded.
    """
    if (
        not isinstance(run_ids, (list, tuple))
        or len(run_ids) > 100
        or any(not isinstance(value, str) or not value for value in run_ids)
    ):
        raise ValueError("run_ids must contain at most 100 nonempty run IDs.")
    if not isinstance(version_id, str) or not version_id:
        raise ValueError("version_id must be a nonempty version ID.")
    if not run_ids:
        return {"runs": []}
    ids = list(dict.fromkeys(run_ids))
    with database(store) as db:
        db.execute("BEGIN")
        rows = db.execute(
            f"""SELECT r.id,r.review,
            EXISTS(SELECT 1 FROM query_trial_versions q WHERE q.run=r.id AND q.version=?
                   AND q.origin=CASE WHEN e.run IS NULL THEN 'managed' ELSE 'import' END)
            OR (e.run IS NULL AND r.generator_used AND json_extract(s.spec,'$.generatorVersionId')=?) AS used
            FROM runs r JOIN reviews s ON s.id=r.review LEFT JOIN external_reports e ON e.run=r.id
            WHERE r.id IN ({_placeholders(ids)})""",
            (version_id, version_id, *ids),
        ).fetchall()
        by_id = {
            row["id"]: dict(
                id=row["id"], reviewId=row["review"], usedVersionIds=[version_id] if row["used"] else []
            )
            for row in rows
        }
        return {"runs": [by_id[run] for run in ids if run in by_id]}


def version_page(store, *, limit=100, cursor=None):
    """Retained versions, including old unexecuted ones, newest insertion first."""
    _limit(limit, 500)
    scope = _scope(store, "versions")
    previous = _decode(cursor, scope)
    with database(store) as db:
        db.execute("BEGIN")
        watermark = (
            previous["watermark"]
            if previous
            else db.execute("SELECT COALESCE(MAX(rowid),0) FROM versions").fetchone()[0]
        )
        before = previous["last"] if previous else watermark + 1
        if type(before) is not int or not 0 < before <= watermark + 1:
            raise ValueError("Invalid version cursor. Refresh the first page.")
        rows = db.execute(
            f"""SELECT rowid AS position,* FROM versions WHERE {LEGACY_VERSION_FILTER}
                AND rowid<=? AND rowid<? ORDER BY rowid DESC LIMIT ?""",
            (watermark, before, limit + 1),
        ).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        versions, truncated = [], False
        for row in rows:
            item = version_info(row)
            if len(item["dependencies"]) > 1000:
                item["dependencies"] = item["dependencies"][:1000]
                item["projectionTruncated"] = truncated = True
            for key in ("description", "name"):
                if len(item.get(key, "")) > 4000:
                    item[key] = item[key][:4000]
                    item["projectionTruncated"] = truncated = True
            versions.append(item)
        return dict(
            versions=versions,
            hasMore=more,
            limit=limit,
            truncated=truncated,
            nextCursor=_cursor(scope, watermark, rows[-1]["position"]) if more else None,
        )


def graph_page(store, *, limit=50, cursor=None, focus_version=None, focus_run=None, max_versions=300):
    """A bounded run page with selected version context; full graph is explicit."""
    _limit(limit, 100)
    _limit(max_versions, 1000, "max_versions")
    if focus_version is not None and (not isinstance(focus_version, str) or not focus_version):
        raise ValueError("focus_version must be a nonempty version ID.")
    if focus_run is not None and (not isinstance(focus_run, str) or not focus_run):
        raise ValueError("focus_run must be a nonempty run ID.")
    with database(store) as db:
        db.execute("BEGIN")
        rows, page = _page_rows(db, store, limit, cursor, focus_version, focus_run)
        runs, truncated = _projections(db, rows, details=True, max_refs=max_versions)
        seeds = [focus_version] if focus_version else []
        if focus_version:
            adjacent = db.execute(
                """SELECT target FROM version_edges WHERE source=?
                UNION SELECT source FROM version_edges WHERE target=?
                UNION SELECT base FROM version_derivations WHERE version=?
                UNION SELECT version FROM version_derivations WHERE base=? LIMIT ?""",
                (focus_version, focus_version, focus_version, focus_version, max_versions + 1),
            ).fetchall()
            seeds.extend(row[0] for row in adjacent)
            truncated |= len(adjacent) >= max_versions
        for run in runs:
            for key in MEMBERS:
                seeds.extend(run[key])
            if run.get("generatorVersionId"):
                seeds.append(run["generatorVersionId"])
        # Include recent unexecuted artifacts on an unfocused first page.
        if not focus_version and not focus_run and not cursor:
            seeds.extend(
                row[0]
                for row in db.execute(
                    f"SELECT id FROM versions WHERE {LEGACY_VERSION_FILTER} ORDER BY rowid DESC LIMIT ?",
                    (max_versions + 1,),
                )
            )
        selected, pending = {}, list(dict.fromkeys(seeds))
        while pending and len(selected) < max_versions:
            batch_size = min(400, max_versions - len(selected))
            batch = [v for v in pending[:batch_size] if v not in selected]
            pending = pending[batch_size:]
            if not batch:
                continue
            found = {
                row["id"]: row
                for row in db.execute(
                    f"SELECT * FROM versions WHERE {LEGACY_VERSION_FILTER} AND id IN ({_placeholders(batch)})",
                    batch,
                )
            }
            for key in batch:
                if key not in found:
                    continue
                row = found[key]
                selected[key] = row
                pending.extend(
                    v
                    for v in json.loads(row["spec"]).get("dependencies", [])[: max_versions + 1]
                    if v not in selected and v not in pending
                )
        truncated |= any(v not in selected for v in pending)
        ids = set(selected)
        versions = []
        for row in selected.values():
            item = version_info(row)
            visible = [v for v in item["dependencies"] if v in ids]
            truncated |= len(visible) != len(item["dependencies"])
            item["dependencies"] = visible
            if "description" in item:
                truncated |= len(item["description"]) > 4000
                item["description"] = item["description"][:4000]
            versions.append(item)
        visual_envs = {v["id"] for v in versions if v.get("visual")}
        for item in versions:
            if item["kind"] == "task" and visual_envs.intersection(item["dependencies"]):
                item["visual"] = True
        visual_tasks = {v["id"] for v in versions if v["kind"] == "task" and v.get("visual")}
        for item in versions:
            if (
                item["kind"] == "instance"
                and not item["fileCount"]
                and visual_tasks.intersection(item["dependencies"])
                and not json.loads(selected[item["id"]]["spec"]).get("private")
            ):
                item["visual"] = True
        for run in runs:
            for key in MEMBERS:
                visible = [v for v in run[key] if v in ids]
                if len(visible) != len(run[key]):
                    run["projectionTruncated"] = truncated = True
                run[key] = visible
        derivations = []
        if ids:
            ordered_ids = sorted(ids)
            for offset in range(0, len(ordered_ids), 400):
                batch = ordered_ids[offset : offset + 400]
                for row in db.execute(
                    f"SELECT * FROM version_derivations WHERE version IN ({_placeholders(batch)}) ORDER BY created,version",
                    batch,
                ):
                    if row["base"] in ids:
                        derivations.append(derivation_info(row))
                    else:
                        truncated = True
            derivations.sort(key=lambda item: (item["createdAt"], item["versionId"]))
        page.update(truncated=truncated, maxVersions=max_versions)
        if focus_version:
            page["focusVersion"] = focus_version
        if focus_run:
            page["focusRun"] = focus_run
        return dict(versions=versions, runs=runs, derivations=derivations, page=page)


def trial_page(
    store, run_id, *, limit=50, cursor=None, include_evidence=False, states=None, candidate_version_id=None
):
    """Page trials in retained insertion order; raw payloads are opt-in and capped."""
    _limit(limit, 200)
    if type(include_evidence) is not bool:
        raise ValueError("include_evidence must be a boolean.")
    if states is not None:
        if (
            not isinstance(states, (list, tuple))
            or not states
            or any(not isinstance(state, str) or state not in STATES for state in states)
        ):
            raise ValueError("states must be a nonempty list of known trial states.")
        states = sorted(set(states))
    if candidate_version_id is not None and (
        not isinstance(candidate_version_id, str) or not candidate_version_id
    ):
        raise ValueError("candidate_version_id must be a nonempty version ID.")
    scope = _scope(store, "trials", [run_id, include_evidence, states, candidate_version_id])
    previous = _decode(cursor, scope)
    with database(store) as db:
        db.execute("BEGIN")
        get_run(db, run_id)
        imported = db.execute("SELECT 1 FROM external_reports WHERE run=?", (run_id,)).fetchone() is not None
        table = "external_trials" if imported else "trials"
        watermark = (
            previous["watermark"]
            if previous
            else db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table} WHERE run=?", (run_id,)).fetchone()[
                0
            ]
        )
        after = previous["last"] if previous else 0
        if type(after) is not int or not 0 <= after <= watermark:
            raise ValueError("Invalid trial cursor. Refresh the first page.")
        # Project through JSON functions so large evidence/attempt bodies stay in SQLite.
        selection = (
            "spec"
            if include_evidence
            else """json_object(
            'id',json_extract(spec,'$.id'), 'candidateVersionId',json_extract(spec,'$.candidateVersionId'),
            'instanceVersionId',json_extract(spec,'$.instanceVersionId'), 'taskVersionId',json_extract(spec,'$.taskVersionId'),
            'state',json_extract(spec,'$.state'), 'metrics',json_extract(spec,'$.metrics'),
            'repetition',json_extract(spec,'$.repetition'), 'seed',json_extract(spec,'$.seed'),
            'error',substr(json_extract(spec,'$.error'),1,4000), 'attemptCount',COALESCE(json_array_length(spec,'$.attempts'),0),
            'usedVersionIds',json_extract(spec,'$.usedVersionIds'))"""
        )
        filters, filter_args = [], []
        if states or candidate_version_id:
            conditions = ["run=?", "origin=?"]
            filter_args.extend([run_id, "import" if imported else "managed"])
            if states:
                conditions.append("state IN (" + _placeholders(states) + ")")
                filter_args.extend(states)
            if candidate_version_id:
                conditions.append("candidate=?")
                filter_args.append(candidate_version_id)
            identity = "external_id" if imported else "id"
            filters.append(
                f"{identity} IN (SELECT identity FROM query_trials WHERE " + " AND ".join(conditions) + ")"
            )
        condition = " AND " + " AND ".join(filters) if filters else ""
        rows = db.execute(
            f"SELECT rowid,{selection} AS payload FROM {table} WHERE run=? AND rowid>? AND rowid<=? {condition} ORDER BY rowid LIMIT ?",
            (run_id, after, watermark, *filter_args, limit + 1),
        ).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        trials = []
        for row in rows:
            trial = json.loads(row["payload"])
            trial.pop("coordinateVersionIds", None)
            if not include_evidence:
                trial["attempts"] = []
            elif len(row["payload"].encode()) > 65536:
                trial = {
                    key: trial[key]
                    for key in (
                        "id",
                        "candidateVersionId",
                        "instanceVersionId",
                        "taskVersionId",
                        "state",
                        "repetition",
                        "seed",
                        "metrics",
                    )
                    if key in trial
                }
                trial.update(attempts=[], evidenceUnavailable="too-large")
            trial["usedVersionIds"] = (trial.get("usedVersionIds") or [])[:300]
            trials.append(trial)
        if not imported and trials:
            replay = {
                row[0]
                for row in db.execute(
                    f"SELECT trial FROM trial_replays WHERE trial IN ({_placeholders(trials)})",
                    [t["id"] for t in trials],
                )
            }
            for trial in trials:
                if trial["id"] in replay:
                    trial["replay"] = True
        return dict(
            runId=run_id,
            trials=trials,
            hasMore=more,
            limit=limit,
            nextCursor=_cursor(scope, watermark, rows[-1]["rowid"]) if more else None,
        )


def summary(store, run_id):
    """One run's comparison aggregates without loading trial/evidence bodies."""
    with database(store) as db:
        db.execute("BEGIN")
        rows, _ = _page_rows(db, store, 1, None, focus_run=run_id)
        runs, _ = _projections(db, rows, details=True)
        result = runs[0]
        result["aggregates"] = result["summary"]["aggregates"]
        raw = db.execute(
            """SELECT summary FROM external_reports WHERE run=?
            UNION ALL SELECT json_extract(report,'$.stats') FROM harbor_jobs WHERE run=? LIMIT 1""",
            (run_id, run_id),
        ).fetchone()
        if raw and raw[0]:
            if len(raw[0].encode()) <= 65536:
                result["externalSummary"] = json.loads(raw[0])
            else:
                result["externalSummaryUnavailable"] = "too-large"
        return result


def trial_evidence(store, run_id, trial_id, *, max_bytes=65536):
    """Fetch one explicitly selected retained trial, with an enforced byte cap."""
    _limit(max_bytes, 262144, "max_bytes")
    if not isinstance(trial_id, str) or not trial_id:
        raise ValueError("trial_id must be a nonempty trial ID.")
    with database(store) as db:
        db.execute("BEGIN")
        get_run(db, run_id)
        imported = db.execute("SELECT 1 FROM external_reports WHERE run=?", (run_id,)).fetchone() is not None
        table, identity = ("external_trials", "json_extract(spec,'$.id')") if imported else ("trials", "id")
        row = db.execute(
            f"""SELECT length(CAST(spec AS BLOB)) AS size,
            CASE WHEN length(CAST(spec AS BLOB))<=? THEN spec ELSE NULL END AS payload
            FROM {table} WHERE run=? AND {identity}=?""",
            (max_bytes, run_id, trial_id),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown trial {trial_id!r} in this run.")
        result = dict(runId=run_id, trialId=trial_id, size=row["size"])
        if row["payload"] is None:
            return dict(result, unavailable="too-large")
        trial = json.loads(row["payload"])
        trial.pop("coordinateVersionIds", None)
        if not imported and db.execute("SELECT 1 FROM trial_replays WHERE trial=?", (trial_id,)).fetchone():
            trial["replay"] = True
        return dict(result, trial=trial)


def trial_charts(store, run_id, trial_id):
    """Read only the optional chart data for one retained trial (24 KiB maximum)."""
    maximum = 24 * 1024
    with database(store) as db:
        db.execute("BEGIN")
        get_run(db, run_id)
        imported = db.execute("SELECT 1 FROM external_reports WHERE run=?", (run_id,)).fetchone()
        table, identity = ("external_trials", "json_extract(spec,'$.id')") if imported else ("trials", "id")
        row = db.execute(
            f"""WITH selected AS (
                SELECT CASE WHEN json_type(spec,'$.evidence.optpilotCharts')='object'
                       THEN json_extract(spec,'$.evidence.optpilotCharts') END AS charts
                FROM {table} WHERE run=? AND {identity}=?
            )
            SELECT length(CAST(charts AS BLOB)) AS size,
                   CASE WHEN length(CAST(charts AS BLOB))<=? THEN charts END AS payload
            FROM selected""",
            (run_id, trial_id, maximum),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown trial {trial_id!r} in this run.")
        result = dict(runId=run_id, trialId=trial_id)
        if row["size"] is None:
            return result
        if row["payload"] is None:
            return dict(result, unavailable="too-large")
        return dict(result, chartData=json.loads(row["payload"]))


def generation_page(store, run_id, *, limit=20, cursor=None):
    """Page retained generator receipts; oversized inputs are explicitly omitted."""
    _limit(limit, 100)
    scope = _scope(store, "generations", run_id)
    previous = _decode(cursor, scope)
    with database(store) as db:
        db.execute("BEGIN")
        get_run(db, run_id)
        watermark = (
            previous["watermark"]
            if previous
            else db.execute(
                "SELECT COALESCE(MAX(rowid),0) FROM generations WHERE run=?", (run_id,)
            ).fetchone()[0]
        )
        after = previous["last"] if previous else 0
        if type(after) is not int or not 0 <= after <= watermark:
            raise ValueError("Invalid generation cursor. Refresh the first page.")
        rows = db.execute(
            """SELECT rowid,id,length(CAST(spec AS BLOB)) AS size,
            CASE WHEN length(CAST(spec AS BLOB))<=65536 THEN spec ELSE
                json_object('id',id,'generatorVersionId',json_extract(spec,'$.generatorVersionId'),
                    'state',json_extract(spec,'$.state'),'candidateVersionIds',json_extract(spec,'$.candidateVersionIds'),
                    'error',substr(json_extract(spec,'$.error'),1,4000)) END AS payload
            FROM generations WHERE run=? AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?""",
            (run_id, after, watermark, limit + 1),
        ).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        generations = []
        for row in rows:
            item = json.loads(row["payload"])
            if row["size"] > 65536:
                item.update(
                    inputUnavailable="too-large",
                    candidateVersionIds=(item.get("candidateVersionIds") or [])[:300],
                )
            generations.append(item)
        return dict(
            runId=run_id,
            generations=generations,
            limit=limit,
            hasMore=more,
            nextCursor=_cursor(scope, watermark, rows[-1]["rowid"]) if more else None,
        )
