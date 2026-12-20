#!/usr/bin/env python3
"""Exercise an installed Core distribution from an empty directory."""

import json
import os
from pathlib import Path
import subprocess
import sysconfig
import tempfile


def check_definition_project(cli, project):
    store = project / ".optpilot" / "experiments"
    schema = "https://optpilot.io/schemas/definition-v1.schema.json"

    def definition(kind, spec, identity, *, base=None):
        path = project / "definitions" / f"{identity}.json"
        document = {"$schema": schema, "kind": kind, "spec": spec}
        path.write_text(json.dumps(document), encoding="utf-8")
        revision = ("--base", base, "--summary", "Update environment configuration") if base else ()
        name = "机加装配厂" if kind == "Environment" else "离线接口"
        result = json.loads(cli("definition", "save", str(path), "--store", str(store),
                                "--id", identity, "--name", name, *revision, cwd=project))
        assert result["name"] == name, result
        return result["ref"], document

    interface, _ = definition("EnvironmentInterface", {"operations": {}, "events": {}},
                              "offline-interface")
    source = project / "仿真 source"
    source.mkdir()
    entry = source / "demo.py"
    entry.write_bytes(b'raise RuntimeError("Registration must not run this program.")\r\n')
    (source / "日志 模板").mkdir()
    fixed_source = json.loads(cli("definition", "freeze", str(source), "--store", str(store), cwd=project))
    environment, original = definition("Environment", {
        "environment_interface": interface,
        "implementation": {"source": fixed_source, "command": ["python", "demo.py"],
                           "options_schema": {"type": "null"}},
        "mode": "create", "config": {}, "backends": {},
    }, "offline-environment")
    entry.write_bytes(b'raise RuntimeError("Registration must not run a revision either.")\n')
    new_source = json.loads(cli("definition", "freeze", str(source), "--store", str(store), cwd=project))
    assert fixed_source != new_source, (fixed_source, new_source)
    revised_spec = dict(original["spec"], config={"label": "现场配置"})
    revised_spec["implementation"] = dict(revised_spec["implementation"], source=new_source)
    revised, revised_document = definition(
        "Environment", revised_spec, "offline-environment", base=environment,
    )
    # Each call uses a separate CLI process and reopens the saved ledger.
    graph = json.loads(cli("definition", "graph", "--store", str(store), cwd=project))
    records = {record["ref"]: record for record in graph["definitions"]}
    assert set(records) == {interface, environment, revised}, records
    assert records[environment]["dependencies"] == [interface], records[environment]
    assert records[revised]["dependencies"] == [interface], records[revised]
    assert records[revised]["name"] == "机加装配厂", records[revised]
    saved = json.loads(cli("definition", "show", environment, "--store", str(store), cwd=project))
    assert saved["document"] == original, saved
    archive = project / "定义 bundle.zip"
    imported_store = project / "导入 project"
    cli("definition", "bundle", "export", str(archive), "--store", str(store),
        "--root", revised, cwd=project)
    checked = json.loads(cli("definition", "bundle", "inspect", str(archive), cwd=project))
    assert checked["integrity_verified"] and checked["roots"] == [revised], checked
    imported = json.loads(cli("definition", "bundle", "import", str(archive),
                              "--store", str(imported_store), cwd=project))
    assert imported["integrity_verified"] and not imported["executed"], imported
    restored = json.loads(cli("definition", "show", revised, "--store", str(imported_store), cwd=project))
    assert restored["document"] == revised_document, restored
    assert restored["derivation"]["base"] == environment, restored


def write_manifest_project(project):
    project.mkdir()
    manifest = {
        "environments": [{"id": "local"}],
        "tasks": [{
            "id": "score",
            "environment": "local",
            "evaluator": "grade.py:evaluate",
            "decisionContract": {"format": "parameters", "schema": {"points": {"valueType": "int"}}},
            "metrics": ["score"],
        }],
        "instances": [{"id": "sample", "task": "score"}],
        "suites": [{"id": "sample-set", "instances": ["sample"]}],
        "candidates": [
            {"id": name, "format": "parameters", "value": {"points": points}}
            for name, points in (("baseline", 1), ("alternative", 2))
        ],
        "studies": [{
            "id": "compare-points", "title": "比较得分", "suiteIds": ["sample-set"],
            "candidateIds": ["baseline", "alternative"], "repetitions": 5,
            "metric": "score", "direction": "maximize",
        }],
    }
    (project / "optpilot.experiment.yaml").write_text(json.dumps(manifest), encoding="utf-8")
    (project / "grade.py").write_text(
        'def evaluate(candidate, context):\n    return {"metrics": {"score": candidate["points"]}}\n',
        encoding="utf-8",
    )


def main():
    with tempfile.TemporaryDirectory(prefix="optpilot-installed-") as temp:
        root = Path(temp)
        env = {
            **os.environ,
            "OPTPILOT_RESOURCE_STORE": str(root / "resources"),
            "OPTPILOT_DATA_DIR": str(root / "data"),
        }
        env.pop("PYTHONPATH", None)
        executable = Path(sysconfig.get_path("scripts")) / ("optpilot.exe" if os.name == "nt" else "optpilot")

        def cli(*args, cwd=root, human=False):
            # A redirected Windows command may use a legacy code page. The
            # installed launcher must still preserve all values in its JSON.
            return subprocess.check_output(
                [str(executable), *args], cwd=cwd,
                env={**env, "PYTHONIOENCODING": "utf-8" if human else "cp1252"},
                text=True, encoding="utf-8" if human else "ascii",
            )

        assert "demo" not in cli("--help", human=True).replace(",", " ").split()
        cli("init", "definition project", human=True)
        initialized = root / "definition project"
        report = json.loads(cli("doctor", "--project", ".", "--json", cwd=initialized))
        assert report["ok"], report
        assert any(check["name"] == "project-definition" and check["status"] == "ok"
                   for check in report["checks"])
        check_definition_project(cli, initialized)
        project = "first experiment"
        write_manifest_project(root / project)
        result = json.loads(cli("experiment", "run", "--project", project, "--study", "compare-points"))
        run_id = result["id"]
        assert result["state"] == "succeeded" and result["completedTrials"] == 10, result
        assert result["title"] == "比较得分", result
        detail = json.loads(cli("experiment", "detail", "--project", project, run_id))
        assert detail["aggregates"] == result["aggregates"]
        assert len(detail["trials"]) == 10
        receipts = [attempt.get("runtimeReceipt") for trial in detail["trials"]
                    for attempt in trial.get("attempts", [])]
        assert receipts and all(receipt and receipt["origin"] == "local-python" for receipt in receipts)
        summary = json.loads(cli("experiment", "summary", "--project", project, run_id))
        assert summary["completedTrials"] == 10 and "trials" not in summary
        first = json.loads(cli("experiment", "trials", "--project", project, run_id, "--limit", "3"))
        assert len(first["trials"]) == 3 and first["hasMore"]
        second = json.loads(cli("experiment", "trials", "--project", project, run_id,
                               "--limit", "3", "--cursor", first["nextCursor"]))
        assert not ({trial["id"] for trial in first["trials"]} & {trial["id"] for trial in second["trials"]})
        cli("experiment", "report", "--project", project, run_id, "--output", "comparison.html")
        assert (root / "comparison.html").is_file()
        cli("experiment", "bundle", "--project", project, run_id,
            "--output", "experiment.zip", "--include-private")
        inspected = json.loads(cli("experiment", "bundle-inspect", "experiment.zip"))
        assert inspected["verified"], inspected
        cli("experiment", "bundle-restore", "experiment.zip", "--destination", "received")
        restored = json.loads(cli("experiment", "detail", "--store", "received", run_id))
        assert restored["aggregates"] == detail["aggregates"]
        replay = json.loads(cli("experiment", "run", "--store", "received", "--review", detail["reviewId"]))
        assert replay["state"] == "succeeded" and replay["aggregates"] == detail["aggregates"]
        report = json.loads(cli("doctor", "--project", project, "--json"))
        assert report["ok"], report
        print("Installed Core definition revision and archive import, manifest comparison, receipts, pages, report, restore/replay and diagnostics passed.")


if __name__ == "__main__":
    main()
