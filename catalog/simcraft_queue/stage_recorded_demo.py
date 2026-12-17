"""Build a portable, read-only Desktop demo from a fresh synthetic queue run."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from optpilot import __version__
from optpilot.definition_resources import verify_resource
from optpilot.evaluation_ledger_archive import open_shared_read_only
from optpilot.evaluation_queries import evaluation_page, evaluation_report
from optpilot.evaluation_simulation import evaluation_measurement_playback


EXAMPLE = Path(__file__).resolve().parent
CORE = EXAMPLE.parents[1]
MODEL_FILES = {"model.py", "playback.html", "workbench.json"}
EXPECTED = {
    "peer": ([1, 2], {"backlog": 3, "completed": 3, "waiting": 8}),
    "creator": ([3, 4], {"backlog": 0, "completed": 6, "waiting": 10}),
}
MAX_DEMO_BYTES = 24 * 1024 * 1024
HOST_PATH = re.compile(
    rb"/(?:Users|home|root|tmp|private/tmp|(?:private/)?var/(?:tmp|folders))/[^\s'\"\x00/]+"
    rb"|(?<!\w)[A-Z]:[\\/]+(?:Users|Documents and Settings)[\\/]+",
    re.IGNORECASE,
)


def scan_build_paths(ledger, scratch):
    """Reject common home and temp path prefixes outside the synthetic build."""
    aliases = {str(scratch), str(scratch).removeprefix("/private")}
    for path in aliases:
        ledger = ledger.replace(os.fsencode(path + "/"), b"@demo-build/")
    if HOST_PATH.search(ledger):
        raise ValueError("Synthetic playback ledger contains an unexpected host path.")


def stage_facts(archive, digest, store, sdk):
    with open_shared_read_only(archive, sha256=digest) as (database, verified):
        runs = {run["evaluation_run_id"]: run for run in verified["runs"]}
        if set(runs) != EXPECTED.keys():
            raise ValueError("The demo must contain exactly the queue's two sealed runs.")
        reports = []
        systems, scenes = set(), set()
        for role, (ticks, score) in EXPECTED.items():
            version = runs[role]["evaluation_version"]
            run, = evaluation_page(store, evaluation_version=version)["evaluations"]
            if run["id"] != role or run["sealed_at"] is None:
                raise ValueError("The demo does not contain the expected sealed queue run.")
            revision = run["report_revision"]
            row, = evaluation_report(store, version, role, revision=revision)["report"]["rows"]
            measurement, = row["measurement_ids"]
            result, = row["scores"]
            if result["status"] != "complete" or result["value"] != score:
                raise ValueError("The demo queue results differ from the expected metrics.")
            recording = evaluation_measurement_playback(
                store, version, role, revision=revision, measurement_id=measurement,
            )["playback"]
            events = recording["events"]
            if ([event["system_time"] for event in events] != ticks
                    or any(event["name"] != "queue_tick" for event in events)
                    or events[-1]["data"] != score):
                raise ValueError("The queue report and its saved measurements disagree.")
            systems.add(recording["system_id"])
            scenes.add(recording.get("scene_environment_version", recording["environment_version"]))
            reports.append({"run_id": role, "evaluation_version": version, "report_revision": revision,
                            "measurement_id": measurement, "ticks": ticks, "score": score})
        if len(systems) != 1 or len(scenes) != 1:
            raise ValueError("The archived reports must show two windows on the same recorded queue.")
        scene, = scenes
        record, = database.execute("SELECT spec FROM versions WHERE id=?", (scene,)).fetchone()
        adapter = json.loads(record)["document"]["spec"]["implementation"]
        directories = verify_resource(database, adapter["source"])["entries"]
        files = {item["path"]: item["blob"] for item in directories if item["kind"] == "file"}
        if set(files) != {"binding.json", "provider.py", *(f"project/{name}" for name in MODEL_FILES)}:
            raise ValueError("The frozen simulation contains files outside the public queue model.")

        def contents(name):
            return verify_resource(database, {"class": "File", "ref": files[name]})

        if json.loads(contents("binding.json"))["simcraft"] != {
            "version": sdk["version"], "sha256": sdk["package_sha256"],
        }:
            raise ValueError("The recorded model was not bound to the approved SimCraft package.")
        for name in MODEL_FILES:
            if contents(f"project/{name}") != (EXAMPLE / "simulation" / name).read_bytes():
                raise ValueError(f"Frozen demo file {name} differs from the public queue source.")
    return reports


def build(scratch, destination):
    scratch = scratch.resolve(strict=True)
    if (os.name != "posix" or scratch.parent != Path("/tmp").resolve()
            or not re.fullmatch(r"optpilot-public-queue\.[a-zA-Z0-9]+", scratch.name)
            or scratch.stat().st_mode & 0o077):
        raise ValueError("Use a private /tmp/optpilot-public-queue.XXXXXXXX directory on a POSIX host.")
    if sys.prefix == sys.base_prefix or not Path(sys.prefix).resolve().is_relative_to(scratch):
        raise ValueError("Run with a dedicated virtual environment in that directory.")
    executable = Path(sys.executable)
    if not executable.parent.resolve(strict=True).is_relative_to(scratch):
        raise ValueError("The selected Python executable must be reached through the demo environment.")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Choose a destination that does not exist: {destination}")
    sdk = json.loads((EXAMPLE / "provenance.json").read_text(encoding="utf-8"))["upstream"]
    with TemporaryDirectory(prefix="capture-", dir=scratch) as temporary:
        work = Path(temporary)
        (work / "home").mkdir(mode=0o700)
        output = work / "export"
        # A fresh execution is the only input. User project stores, ambient
        # credentials, and captured teaching sessions cannot enter the demo.
        subprocess.run([sys.executable, str(CORE / "tests/core/test_simcraft_shared_evaluation.py"),
                        "_qualify_imported"], cwd=work, check=True, timeout=180, env={
                            "HOME": str(work / "home"), "TMPDIR": str(work),
                            "PATH": str(executable.parent) + os.pathsep + os.defpath,
                            "PYTHONPATH": str(CORE / "src"), "PYTHONDONTWRITEBYTECODE": "1",
                            "PYTHONUTF8": "1", "OPTPILOT_RESOURCE_STORE": str(work / "resources"),
                            "OPTPILOT_SIMCRAFT_PLAYBACK_DEMO": str(output),
                        })
        archive = output / "queue-evaluations.sqlite3"
        if not 0 < archive.stat().st_size <= MAX_DEMO_BYTES:
            raise ValueError("Synthetic playback ledger exceeds its release size limit.")
        content = archive.read_bytes()
        scan_build_paths(content, scratch)
        digest = sha256(content).hexdigest()
        stored = output / "Recorded queue/.optpilot/experiments"
        if sha256((stored / "experiments.sqlite3").read_bytes()).hexdigest() != digest:
            raise ValueError("The recorded project differs from the verified sealed archive.")
        reports = stage_facts(archive, digest, stored, sdk)

    destination.mkdir()
    store = destination / ".optpilot/experiments"
    store.mkdir(parents=True)
    (store.parent / "definition-v1").touch(exist_ok=False)
    (store / "experiments.sqlite3").write_bytes(content)
    shutil.copyfile(CORE / "LICENSE", destination / "LICENSE")
    shutil.copyfile(EXAMPLE / "recorded-demo.md", destination / "README.md")
    manifest = {
        "format": "optpilot.simcraft-queue-demo.v1", "core_version": __version__,
        "simcraft_version": sdk["version"], "simcraft_package_sha256": sdk["package_sha256"],
        "ledger": {"file": ".optpilot/experiments/experiments.sqlite3", "sha256": digest, "size": len(content)},
        "reports": reports,
    }
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("destination", type=Path, help="New folder to open in Desktop")
    arguments = parser.parse_args()
    print(json.dumps(build(arguments.scratch, arguments.destination.absolute()), indent=2))
