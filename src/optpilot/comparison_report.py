"""Export a standalone, escaped comparison summary from recorded experiment data."""

from __future__ import annotations

from html import escape
import json
from pathlib import Path

from . import __version__


def comparison(store, run_id, *, include_evidence=False):
    from .experiment import detail, version
    from ._comparison_analysis import matched_comparisons, runtime_summary

    result = detail(store, run_id)
    observed = set(result["usedVersionIds"])
    version_ids = set(observed)
    version_ids.update(result.get("candidateVersionIds", []))
    versions = [version(store, identifier) for identifier in sorted(version_ids)]
    report = {
        "schema": "optpilot.comparison-report.v1",
        "exportedByCoreVersion": __version__,
        "run": {
            key: result[key]
            for key in (
                "id",
                "reviewId",
                "title",
                "state",
                "executionOrigin",
                "createdAt",
                "finishedAt",
                "completedTrials",
            )
            if key in result
        },
        "reviewedConfiguration": {
            key: result[key]
            for key in (
                "runner",
                "metric",
                "direction",
                "plannedTrials",
                "repetitions",
                "seed",
                "generationBudget",
                "candidateVersionIds",
                "instanceVersionIds",
                "suiteVersionIds",
            )
            if key in result
        },
        "observedVersionIds": sorted(observed),
        "aggregates": result["aggregates"],
        "matchedComparisons": matched_comparisons(result),
        "runtime": runtime_summary(result),
        "trialStates": {
            state: sum(t["state"] == state for t in result["trials"])
            for state in ("queued", "running", "succeeded", "failed", "cancelled")
        },
        "versions": [
            {
                "id": item["version"]["id"],
                "name": item["version"]["name"],
                "kind": item["version"]["kind"],
                "revision": item["version"]["revision"],
                "scope": "observed" if item["version"]["id"] in observed else "review-only",
                "files": item["files"],
            }
            for item in versions
        ],
        "includesEvidence": include_evidence,
        "limitations": [
            "This report describes recorded observations, not a guarantee of future performance.",
            "Compare candidates only when task inputs, cases and run conditions match.",
            "Missing or failed trials are not measured zero scores.",
            "File hashes identify source content; they do not establish an identical execution environment.",
            "This summary is not an executable experiment backup.",
        ],
    }
    if result.get("external"):
        report["externalCoverage"] = {
            key: result["external"][key]
            for key in ("source", "jobId", "reportedTrials", "importedTrials", "coverage")
            if key in result["external"]
        }
        report["limitations"].append(
            "Reviewed settings describe the selected context, not verified settings of the external job. "
            "Observed versions are explicit bindings to imported records, not proof that the remote job executed those files."
        )
    if include_evidence:
        report["trials"] = result["trials"]
        report["generations"] = result["generations"]
        report["resourceUsage"] = result["resourceUsage"]
        if "externalSummary" in result:
            report["externalSummary"] = result["externalSummary"]
    return report


def html_report(report):
    run = report["run"]
    names = {item["id"]: item["name"] for item in report["versions"]}
    rows = []
    for row in report["aggregates"]:
        for metric, stats in sorted(row["metrics"].items()):
            cells = (
                names.get(row["candidateVersionId"], row["candidateVersionId"]),
                names.get(row["taskVersionId"], row["taskVersionId"]),
                metric,
                f"{stats['mean']:.6g}",
                f"{stats['min']:.6g} – {stats['max']:.6g}",
                str(stats["count"]),
                f"{stats['count']} / {row['totalTrials']}",
            )
            rows.append("<tr>" + "".join("<td>" + escape(cell) + "</td>" for cell in cells) + "</tr>")
        if not row["metrics"]:
            cells = (
                names.get(row["candidateVersionId"], row["candidateVersionId"]),
                names.get(row["taskVersionId"], row["taskVersionId"]),
                "No scored trials",
                "—",
                "—",
                "0",
                f"0 / {row['totalTrials']}",
            )
            rows.append("<tr>" + "".join("<td>" + escape(cell) + "</td>" for cell in cells) + "</tr>")
    facts = "".join(
        "<dt>" + escape(key) + "</dt><dd>" + escape(str(value)) + "</dd>" for key, value in run.items()
    )
    reviewed = "".join(
        "<dt>" + escape(key) + "</dt><dd>" + escape(str(value)) + "</dd>"
        for key, value in report.get("reviewedConfiguration", {}).items()
    )
    coverage = report.get("externalCoverage")
    external = ""
    if coverage:
        external = (
            '<h2>External evidence coverage</h2><p class="note">'
            + escape(
                f"{coverage.get('importedTrials', 0)} of {coverage.get('reportedTrials', 'unknown')} reported trials imported "
                f"({coverage.get('coverage', 'unknown')}). Source: {coverage.get('source', 'unknown')}; "
                f"job: {coverage.get('jobId', 'unknown')}."
            )
            + "</p><p>Reviewed settings are not verified execution settings of the external job."
        )
        if coverage.get("coverage") == "summary":
            external += (
                " Only a summary was imported; no individual trial scores are available in this report."
            )
        external += "</p>"
    states = ", ".join(f"{state}: {count}" for state, count in report["trialStates"].items())
    runtime = report.get("runtime", {})
    runtime_rows = []
    for item in runtime.get("environments", []):
        receipt = item["sampleReceipt"]
        cells = (
            receipt["origin"],
            receipt["python"]["implementation"] + " " + receipt["python"]["version"],
            receipt["platform"]["system"] + " / " + receipt["platform"]["machine"],
            str(item["attempts"]),
            str(item["generations"]),
            receipt["core"]["version"],
        )
        runtime_rows.append("<tr>" + "".join("<td>" + escape(value) + "</td>" for value in cells) + "</tr>")
    paired = report.get("matchedComparisons", {})
    paired_rows = []
    for item in paired.get("comparisons", []):
        cells = (
            names.get(item["baselineVersionId"], item["baselineVersionId"]),
            names.get(item["candidateVersionId"], item["candidateVersionId"]),
            names.get(item["taskVersionId"], item["taskVersionId"]),
            item["metric"],
            f"{item['matchedCases']} / {item['baselineScoredCases']} / {item['candidateScoredCases']}",
            f"{item['meanDelta']:.6g}"
            if "meanDelta" in item
            else item.get("deltaUnavailable", "No matched scores"),
        )
        paired_rows.append("<tr>" + "".join("<td>" + escape(value) + "</td>" for value in cells) + "</tr>")
    versions = "".join(
        "<tr><td>"
        + escape(item["name"])
        + "</td><td>"
        + escape(item["kind"])
        + "</td><td><code>"
        + escape(item["id"])
        + "</code></td><td>"
        + escape(item.get("scope", "unknown"))
        + "</td></tr>"
        for item in report["versions"]
    )
    # Data is escaped text, never scripts, untrusted HTML or externally loaded content.
    payload = escape(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{escape(run["title"])} · OptPilot comparison</title>
<style>body{{font:16px/1.6 system-ui,sans-serif;color:#20202b;margin:40px auto;padding:0 24px;max-width:1120px}}h1{{line-height:1.2}}table{{border-collapse:collapse;width:100%}}th,td{{padding:10px;text-align:left;border-bottom:1px solid #ddd;vertical-align:top}}th{{background:#f3f3f7}}.scroll{{overflow:auto}}dt{{font-weight:600}}dd{{margin:0 0 8px;overflow-wrap:anywhere}}code,pre{{font:13px/1.5 ui-monospace,monospace}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f3f7;padding:16px}}.note{{border-left:4px solid #65517d;padding:8px 16px;background:#f6f3fa}}@media print{{body{{margin:0}}details{{display:block}}}}</style></head>
<body><p>OptPilot · Recorded comparison</p><h1>{escape(run["title"])}</h1>
<p class="note">{escape(states)}. Means use scored trials only. Check coverage before comparing candidates.</p>
{external}
<h2>Scores</h2><p>Wide tables scroll horizontally. Focus a table and use the arrow keys, or swipe, to see every column.</p><div class="scroll" tabindex="0" role="region" aria-label="Recorded scores"><table><thead><tr><th>Candidate</th><th>Task</th><th>Metric</th><th>Mean</th><th>Min – max</th><th>Metric samples</th><th>Scored / recorded</th></tr></thead><tbody>{"".join(rows) or '<tr><td colspan="7">No scored trials recorded.</td></tr>'}</tbody></table></div>
<h2>Matched cases</h2><p>{escape(paired.get("note", "No paired comparison information available."))}</p><div class="scroll" tabindex="0" role="region" aria-label="Matched-case comparisons"><table><thead><tr><th>Baseline</th><th>Candidate</th><th>Task</th><th>Metric</th><th>Matched / baseline / candidate cases</th><th>Mean delta</th></tr></thead><tbody>{"".join(paired_rows) or '<tr><td colspan="6">No eligible matched scores; missing coordinates are not inferred.</td></tr>'}</tbody></table></div>
<p>Scored trials without pairing coordinates: {paired.get("scoredTrialsWithoutPairingCoordinates", 0)}. Additional comparisons omitted: {paired.get("omittedComparisons", 0)}.</p>
<h2>Observed runtime environments</h2><div class="scroll" tabindex="0" role="region" aria-label="Observed runtimes"><table><thead><tr><th>Worker</th><th>Python</th><th>Platform</th><th>Attempts</th><th>Generations</th><th>Core</th></tr></thead><tbody>{"".join(runtime_rows) or '<tr><td colspan="6">No observed runtime receipt is available.</td></tr>'}</tbody></table></div>
<p>Attempts without a valid receipt: {runtime.get("attemptsWithoutReceipt", 0)}; generations without a valid receipt: {runtime.get("generationsWithoutReceipt", 0)}. Environment records omitted: {runtime.get("omittedEnvironmentRecords", 0)}.</p><p>{escape(runtime.get("note", "Historical and external records may not include an execution-environment observation."))}</p>
<h2>Recorded run</h2><dl>{facts}</dl><h2>Reviewed configuration</h2><p>These are requested settings. They are not an observed execution-environment receipt.</p><dl>{reviewed}</dl>
<h2>Saved versions</h2><p>Observed versions are attached to recorded evidence; review-only candidates were selected but have no recorded use in this run.</p><div class="scroll" tabindex="0" role="region" aria-label="Saved versions"><table><thead><tr><th>Name</th><th>Kind</th><th>Immutable version</th><th>Evidence scope</th></tr></thead><tbody>{versions}</tbody></table></div>
<h2>Interpretation</h2><ul>{"".join("<li>" + escape(note) + "</li>" for note in report["limitations"])}</ul>
<p>{"Raw trial evidence and logs are included. Review for private information before sharing." if report["includesEvidence"] else "Raw evidence, logs, source contents and private parameter values are omitted. Review names and file paths before sharing."}</p>
<details><summary>Structured report and file hashes</summary><pre>{payload}</pre></details></body></html>"""


def export(store, run_id, output, *, include_evidence=False):
    path = Path(output)
    report = comparison(store, run_id, include_evidence=include_evidence)
    content = (
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if path.suffix.lower() == ".json"
        else html_report(report)
    )
    with path.open("x", encoding="utf-8") as handle:
        handle.write(content)
    return {"path": str(path.absolute()), "runId": run_id, "includesEvidence": include_evidence}
