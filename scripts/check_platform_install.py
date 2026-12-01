#!/usr/bin/env python3
"""Exercise a wheel-installed Core from an empty directory on every supported OS."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    with tempfile.TemporaryDirectory(prefix="optpilot-installed-") as temp:
        root = Path(temp)
        env = {**os.environ, "OPTPILOT_RESOURCE_STORE": str(root / "resources")}
        env.pop("PYTHONPATH", None)
        def cli(*args):
            return subprocess.check_output([sys.executable, "-m", "optpilot", *args],
                                           cwd=root, env=env, text=True, encoding="utf-8")
        result = json.loads(cli("demo", "example", "--json"))
        assert result["state"] == "succeeded" and result["completedTrials"] == 10, result
        detail = json.loads(cli("experiment", "detail", "--project", "example", result["id"]))
        assert len(detail["trials"]) == 10
        receipts = [attempt.get("runtimeReceipt") for trial in detail["trials"]
                    for attempt in trial.get("attempts", [])]
        assert receipts and all(receipt and receipt["origin"] == "local-python" for receipt in receipts)
        summary = json.loads(cli("experiment", "summary", "--project", "example", result["id"]))
        assert summary["completedTrials"] == 10 and "trials" not in summary
        first = json.loads(cli("experiment", "trials", "--project", "example", result["id"], "--limit", "3"))
        assert len(first["trials"]) == 3 and first["hasMore"]
        second = json.loads(cli("experiment", "trials", "--project", "example", result["id"],
                               "--limit", "3", "--cursor", first["nextCursor"]))
        assert not ({trial["id"] for trial in first["trials"]} & {trial["id"] for trial in second["trials"]})
        cli("experiment", "report", "--project", "example", result["id"], "--output", "comparison.html")
        assert (root / "comparison.html").is_file()
        cli("experiment", "bundle", "--project", "example", result["id"],
            "--output", "experiment.zip", "--include-private")
        inspected = json.loads(cli("experiment", "bundle-inspect", "experiment.zip"))
        assert inspected["verified"], inspected
        cli("experiment", "bundle-restore", "experiment.zip", "--destination", "received")
        restored = json.loads(cli("experiment", "detail", "--store", "received", result["id"]))
        assert restored["aggregates"] == detail["aggregates"]
        replay = json.loads(cli("experiment", "run", "--store", "received", "--review", detail["reviewId"]))
        assert replay["state"] == "succeeded" and replay["aggregates"] == detail["aggregates"]
        report = json.loads(cli("doctor", "--project", "example", "--json"))
        assert report["ok"], report
        print("Installed-wheel demo, receipts, bounded pages, report, portable restore/replay and diagnostics passed.")


if __name__ == "__main__":
    main()
