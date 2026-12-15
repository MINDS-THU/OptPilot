"""Read projections for retained experiment records.

The full graph/detail functions preserve the original public export contract.
Bounded browsing APIs below use indexed keyset pages and never load trial evidence
unless explicitly requested. Execution and mutation stay in experiment.py.
"""

from __future__ import annotations

import hashlib
import json
from statistics import mean

from ._experiment_store import (
    LEGACY_VERSION_FILTER,
    database,
    derivation_info,
    get_review,
    get_run,
    get_trials,
    version_info,
    version_row,
    version_spec,
)
from . import experiment_resource_plan as resources
from ._experiment_browse import (
    history as history,
    graph_page as graph_page,
    trial_page as trial_page,
    run_references as run_references,
    version_page as version_page,
    summary as summary,
    trial_evidence as trial_evidence,
    trial_charts as trial_charts,
    generation_page as generation_page,
)


def selection_for_run(store, run_id):
    """Reconstruct the exact effective authoring selection from a frozen review.

    This is an explicit full-selection read, not a clipped graph projection or
    the original authored syntax. No trial, log, evidence or private input is
    returned. Suite members come from frozen versions, never the working tree.
    """
    from ._experiment_study import prepare

    with database(store) as db:
        db.execute("BEGIN")
        run = get_run(db, run_id)
        try:
            study = get_review(db, run["review"])
            if not isinstance(study, dict) or study.get("id") != run["review"]:
                raise ValueError("The saved review identity is invalid.")
            fields = ("title", "repetitions", "seed", "retries", "timeoutSeconds")
            selection = {key: study[key] for key in fields}
            for key in ("metric", "direction", "sshTarget", "resourceBudgets"):
                if key in study:
                    selection[key] = study[key]
            selection.update(
                suiteIds=study["suiteVersionIds"],
                instanceIds=study["instanceVersionIds"],
                candidateIds=study["candidateVersionIds"],
            )
            if study.get("generatorVersionId"):
                selection.update(
                    generatorId=study["generatorVersionId"], generationBudget=study["generationBudget"]
                )
            # Resolve only the pinned versions. Revalidation catches missing or
            # inconsistent reviews before the UI can author a reduced selection.
            rebuilt = prepare(db, {"versions": []}, selection)
            if any(study.get(key) != value for key, value in rebuilt.items()):
                raise ValueError("The saved review does not match its frozen inputs.")

            # Core appends suite members after explicit instances and dedupes in
            # order. Keep the shortest explicit prefix that reproduces that
            # order; a suite-only review therefore stays suite-only in the UI.
            members = list(
                dict.fromkeys(
                    member
                    for suite in study["suiteVersionIds"]
                    for member in version_spec(db, suite)["dependencies"]
                )
            )
            positions = {member: index for index, member in enumerate(members)}
            prefix, after = len(study["instanceVersionIds"]), len(members)
            for instance in reversed(study["instanceVersionIds"]):
                position = positions.get(instance)
                if position is None or position >= after:
                    break
                prefix -= 1
                after = position
            selection["instanceIds"] = study["instanceVersionIds"][:prefix]
            return selection
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise ValueError(f"Run {run_id!r} has no valid frozen review selection: {error}") from error


def run_summary(db, row, study=None):
    run_id = row["id"]
    study = study or get_review(db, row["review"])
    used = {
        v[0]
        for v in db.execute(
            """
        SELECT DISTINCT edge.value FROM trials, json_each(trials.spec, '$.usedVersionIds') AS edge
        WHERE trials.run=?
        """,
            (run_id,),
        )
    }
    if row["generator_used"]:
        used.add(study["generatorVersionId"])
    completed = db.execute(
        """
        SELECT COUNT(*) FROM trials WHERE run=? AND json_extract(spec,'$.state') IN ('succeeded','failed','cancelled')
        """,
        (run_id,),
    ).fetchone()[0]
    result = dict(
        study,
        id=run_id,
        reviewId=study["id"],
        state=row["state"],
        createdAt=row["created"],
        completedTrials=completed,
        usedVersionIds=sorted(used),
        executionOrigin="managed",
    )
    if row["finished"]:
        result["finishedAt"] = row["finished"]
    if row["error"]:
        result["error"] = row["error"]
    from .external_results import run_metadata

    if study["runner"] == "harbor":
        from .harbor_runner import metadata

        result.update(metadata(db, run_id))
    result.update(run_metadata(db, run_id))
    return result


def aggregate(trials):
    groups = {}
    for trial in trials:
        key = trial["candidateVersionId"], trial["taskVersionId"]
        groups.setdefault(key, []).append(trial)
    aggregates = []
    for (candidate, task), group in groups.items():
        valid = [t for t in group if t["state"] == "succeeded"]
        samples = {}
        for trial in valid:
            for key, value in trial["metrics"].items():
                samples.setdefault(key, []).append(value)
        aggregates.append(
            {
                "candidateVersionId": candidate,
                "taskVersionId": task,
                "totalTrials": len(group),
                "validTrials": len(valid),
                "metrics": {
                    key: {"mean": mean(values), "min": min(values), "max": max(values), "count": len(values)}
                    for key, values in samples.items()
                },
            }
        )
    return aggregates


def detail(store, run_id):
    with database(store) as db:
        db.execute("BEGIN")
        result = run_summary(db, get_run(db, run_id))
        trials = get_trials(db, run_id)
        replay_trials = {
            row[0]
            for row in db.execute(
                "SELECT t.id FROM trials t JOIN trial_replays r ON r.trial=t.id WHERE t.run=?", (run_id,)
            )
        }
        for trial in trials:
            trial.pop("coordinateVersionIds", None)
            if trial["id"] in replay_trials:
                trial["replay"] = True
        from .external_results import detail_metadata

        result.update(trials=trials, aggregates=aggregate(trials))
        result["resourceUsage"] = resources.run_resource_detail(db, run_id)
        result["generations"] = [
            json.loads(row[0])
            for row in db.execute("SELECT spec FROM generations WHERE run=? ORDER BY rowid", (run_id,))
        ]
        if result["runner"] == "harbor":
            from .harbor_runner import metadata

            result.update(metadata(db, run_id, include_summary=True))
        result.update(detail_metadata(db, run_id))
        return result


def graph(store):
    from ._harbor_results import graph_usage
    from .experiment_resources import graph_resources
    from .external_results import graph_trials

    with database(store) as db:
        db.execute("BEGIN")
        usage = graph_resources(db)
        runs = []
        for row in db.execute("SELECT * FROM runs ORDER BY created DESC,rowid DESC"):
            result = run_summary(db, row)
            # Keep the canvas summary small: no evidence, tool logs or private inputs.
            trials = [
                dict(
                    candidateVersionId=t[0],
                    taskVersionId=t[1],
                    state=t[2],
                    metrics=json.loads(t[3] or "{}"),
                    instanceVersionId=t[4],
                )
                for t in db.execute(
                    """
                SELECT candidate, json_extract(spec,'$.taskVersionId'),
                       json_extract(spec,'$.state'), json_extract(spec,'$.metrics'), instance
                FROM trials WHERE run=? ORDER BY rowid
            """,
                    (row["id"],),
                )
            ]
            if result["executionOrigin"] == "import":
                trials = graph_trials(db, row["id"])
            result["summary"] = {
                "resources": usage.get(row["id"], {"items": []}),
                "aggregates": aggregate(trials),
                "states": {
                    state: sum(t["state"] == state for t in trials)
                    for state in ("queued", "running", "succeeded", "failed", "cancelled")
                },
                "activeTrials": [
                    {key: t[key] for key in ("candidateVersionId", "instanceVersionId")}
                    for t in trials
                    if t["state"] == "running"
                ][:3],
                "generating": result["state"] == "running"
                and db.execute(
                    """SELECT 1 FROM generations WHERE run=? AND json_extract(spec,'$.state')='running' LIMIT 1""",
                    (row["id"],),
                ).fetchone()
                is not None,
            }
            harbor_usage = graph_usage(db, result)
            if harbor_usage:
                result["summary"]["resources"]["harbor"] = harbor_usage
            if result["executionOrigin"] == "import":
                result["summary"]["observedScope"] = {
                    "instances": len({t["instanceVersionId"] for t in trials}),
                    "candidates": len({t["candidateVersionId"] for t in trials}),
                }
            runs.append(result)
        version_rows = db.execute(
            f"SELECT * FROM versions WHERE {LEGACY_VERSION_FILTER} ORDER BY rowid"
        ).fetchall()
        versions = [version_info(row) for row in version_rows]
        visual_envs = {item["id"] for item in versions if item.get("visual")}
        for item in versions:
            if item["kind"] == "task" and visual_envs.intersection(item["dependencies"]):
                item["visual"] = True
        visual_tasks = {item["id"] for item in versions if item["kind"] == "task" and item.get("visual")}
        for item, row in zip(versions, version_rows):
            if (
                item["kind"] == "instance"
                and not item["fileCount"]
                and visual_tasks.intersection(item["dependencies"])
                and not json.loads(row["spec"]).get("private")
            ):
                item["visual"] = True
        return {
            "versions": versions,
            "runs": runs,
            "derivations": [
                derivation_info(row)
                for row in db.execute(
                    f"""SELECT d.* FROM version_derivations d JOIN versions v ON d.version=v.id
                        WHERE {LEGACY_VERSION_FILTER} ORDER BY d.rowid"""
                )
            ],
        }


def version(store, version_id):
    """Describe a retained artifact without exposing grader-only Instance values."""
    with database(store) as db:
        row = version_row(db, version_id)
        spec = json.loads(row["spec"])
        files = []
        for path, ref in sorted(spec.pop("fileRefs").items()):
            data = db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()[0]
            files.append({"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        spec.pop("private", None)
        digests = [
            item[0]
            for item in db.execute(
                "SELECT digest FROM version_manifests WHERE version=? ORDER BY digest", (version_id,)
            )
        ]
        detail = {
            "version": version_info(row),
            "definition": spec,
            "files": files,
            "manifestDigests": digests,
        }
        derivation = db.execute("SELECT * FROM version_derivations WHERE version=?", (version_id,)).fetchone()
        if derivation is not None:
            detail["derivation"] = derivation_info(derivation)
        return detail


def version_file(store, version_id, path):
    """Read a bounded preview from this version's blobs, never from working files."""
    with database(store) as db:
        spec = json.loads(version_row(db, version_id)["spec"])
        ref = spec["fileRefs"].get(path)
        if ref is None:
            raise ValueError(f"File {path!r} is not saved in this version.")
        data = db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()[0]
        result = {
            "versionId": version_id,
            "path": path,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        if len(data) > 512 * 1024:
            return {**result, "unavailable": "too-large"}
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            return {**result, "unavailable": "binary"}
        if "\0" in content:
            return {**result, "unavailable": "binary"}
        return {**result, "content": content}
