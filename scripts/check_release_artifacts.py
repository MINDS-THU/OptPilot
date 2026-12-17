#!/usr/bin/env python3
"""Validate release metadata and distribution artifact boundaries."""

from __future__ import annotations

import argparse
import json
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path


#: Never distributable: working notes and untracked research trees.
RESEARCH_SCRATCH_PREFIXES = (
    "design/",
    "designs/",
    "resource/",
)

CORE_FORBIDDEN_SDIST_PREFIXES = (
    ".agents/",
    ".github/",
    ".optpilot-ui/",
    "catalog/",
    "website/",
    "docs/",
    "runs/",
    "scripts/",
    "site/",
    "desktop/",
    "tests/",
    "test_catalog/",
    "workspace/",
    "src/optpilot/_retired_cli.py",
    *RESEARCH_SCRATCH_PREFIXES,
)

CORE_FORBIDDEN_WHEEL_PREFIXES = (
    "optpilot/ui/",
    "optpilot/assistant_assets/",
    "optpilot/docs_assets/",
    "optpilot_examples/",
    "optpilot/_retired_cli.py",
    *RESEARCH_SCRATCH_PREFIXES,
)

# Require critical entry points even if a release checkout itself omits them.
# The distribution check below also discovers every Python module present.
CORE_REQUIRED_WHEEL_ENTRIES = {
    "optpilot/__init__.py",
    "optpilot/__main__.py",
    "optpilot/cli.py",
    "optpilot/definition_cli.py",
    "optpilot/definition_validation.py",
    "optpilot/definition_resources.py",
    "optpilot/definition_store.py",
    "optpilot/definition_bundle.py",
    "optpilot/legacy_candidate_conversion.py",
    "optpilot/evaluation_archive.py",
    "optpilot/evaluation_report_bundle.py",
    "optpilot/evaluation_runtime_bundle.py",
    "optpilot/evaluation_runtime_shards.py",
    "optpilot/evaluation_ledger_archive.py",
    "optpilot/_evaluation_ledger_archive_source.py",
    "optpilot/_evaluation_ledger_archive_snapshot.py",
    "optpilot/_evaluation_runtime_archive_source.py",
    "optpilot/_definition_semantics.py",
    "optpilot/_evaluation_schema.py",
    "optpilot/_evaluation_store.py",
    "optpilot/_evaluation_requests.py",
    "optpilot/_evaluation_records.py",
    "optpilot/_evaluation_computations.py",
    "optpilot/_evaluation_measurements.py",
    "optpilot/_evaluation_executions.py",
    "optpilot/_evaluation_results.py",
    "optpilot/_evaluation_calls.py",
    "optpilot/_evaluation_call_updates.py",
    "optpilot/_evaluation_sources.py",
    "optpilot/function_runtime.py",
    "optpilot/adapter_runtime.py",
    "optpilot/_adapter_transport_contracts.py",
    "optpilot/_native_docker_engine.py",
    "optpilot/docker_execution_backend.py",
    "optpilot/_docker_execution_contract.py",
    "optpilot/_docker_execution_journal.py",
    "optpilot/_docker_execution_resources.py",
    "optpilot/_docker_execution_worker.py",
    "optpilot/sdk/__init__.py",
    "optpilot/sdk/protocol.py",
    "optpilot/sdk/journal.py",
    "optpilot/evaluation_ledger.py",
    "optpilot/evaluation_preflight.py",
    "optpilot/local_evaluation.py",
    "optpilot/_local_interaction.py",
    "optpilot/evaluation_queries.py",
    "optpilot/_evaluation_activity_queries.py",
    "optpilot/evaluation_simulation.py",
    "optpilot/authoring/contract.json",
    "optpilot/authoring/optpilot-evaluation/SKILL.md",
    "optpilot/config.py",
    "optpilot/runner.py",
    "optpilot/realm/__init__.py",
    # Isolated Generator and its budget ledger.
    "optpilot/_candidate_artifact_capture.py",
    "optpilot/_evaluation_budget_reservations.py",
    "optpilot/_evaluation_candidate_selection.py",
    "optpilot/_evaluation_trial_completion.py",
    "optpilot/_evaluation_trials.py",
    "optpilot/_evaluation_usage_allocations.py",
    "optpilot/_evaluation_wall_time.py",
    # Clock and supervision modules are loaded in workers and during recovery.
    "optpilot/_batch_execution.py",
    "optpilot/_candidate_guardian.py",
    "optpilot/_docker_execution_clock.py",
    "optpilot/_docker_execution_host_guard.py",
    "optpilot/_docker_execution_procedure.py",
    "optpilot/_docker_execution_procedure_host.py",
    "optpilot/_docker_execution_supervisor.py",
    "optpilot/_docker_execution_watchdog.py",
    "optpilot/_evaluation_execution_deadlines.py",
    "optpilot/_generator_execution.py",
    "optpilot/_generator_services.py",
    "optpilot/_interaction_runner.py",
    "optpilot/_procedure_broker.py",
    "optpilot/_procedure_contract.py",
    "optpilot/_procedure_store.py",
    "optpilot/procedure_runtime.py",
    "optpilot/procedure_services.py",
    # Guarded batch startup and settlement can run in separate processes.
    # The adapter loads the bridge by filename, outside normal import discovery.
    "optpilot/_guarded_batch_adapter.py",
    "optpilot/_guarded_settlement.py",
    "optpilot/_batch_adapter_guarded.py",
    "optpilot/_batch_adapter_guarded_bridge.py",
    "optpilot/_batch_adapter_host.py",
    "optpilot/batch_adapter_runtime.py",
    "optpilot/_batch_runner.py",
    "optpilot/_batch_measurements.py",
    "optpilot/_batch_services.py",
    "optpilot/_batch_support.py",
    "optpilot/_batch_coordinator.py",
    "optpilot/_active_schemas.py",
    "optpilot/_background_preparation.py",
    "optpilot/_content_identity.py",
    "optpilot/_evaluation_lifecycle.py",
    "optpilot/_execution_use_runtime.py",
    "optpilot/_experiment_store.py",
    "optpilot/_tool_execution.py",
    "optpilot/_tool_services.py",
    "optpilot/schema_validation.py",
    # SimCraft import, external control and shared service. A base installation
    # can load Core without exercising these lazy imports or installing SimCraft.
    "optpilot/_batch_adapter_host_rpc.py",
    "optpilot/_callback_adapter_host.py",
    "optpilot/_callback_receipts.py",
    "optpilot/_simcraft_callback.py",
    "optpilot/_simcraft_project.py",
    "optpilot/callback_adapter_runtime.py",
    "optpilot/schemas/abstraction-common-v1.schema.json",
    "optpilot/schemas/definition-v1.schema.json",
    "optpilot/schemas/directory-manifest-v1.schema.json",
    "optpilot/sdk/_batch_store.py",
    "optpilot/sdk/_callback_store.py",
    "optpilot/sdk/batch_adapter.py",
    "optpilot/sdk/callback_adapter.py",
    "optpilot/simcraft.py",
    "optpilot/simcraft_service.py",
}

CORE_REQUIRED_SDIST_ENTRIES = {
    "LICENSE",
    "MANIFEST.in",
    "README.md",
    "pyproject.toml",
    *(f"src/{entry}" for entry in CORE_REQUIRED_WHEEL_ENTRIES),
}


def _distributed_executable_paths() -> set[str]:
    """Return executable paths that may appear in a distribution archive."""

    return set(ALLOWED_EXECUTABLE_PATHS)


_GENERATED_METADATA_TEXT = {
    "SOURCES.txt",
    "dependency_links.txt",
    "entry_points.txt",
    "requires.txt",
    "top_level.txt",
}


def _artifact_executable_path_allowed(path: str) -> bool:
    """Whether an executable bit is harmless build-generated metadata.

    Some sync-managed filesystems replace setuptools' generated ``*.txt``
    metadata with mode 0700 even though Git records every source file with the
    correct mode. These files are inert package-manager indexes, not runnable
    payloads; keep the exception narrow so executable source or documentation
    still fails the release check.
    """

    if path in _distributed_executable_paths():
        return True
    parts = path.split("/")
    if not parts or parts[-1] not in _GENERATED_METADATA_TEXT:
        return False
    return any(
        part.endswith((".egg-info", ".dist-info")) for part in parts[:-1]
    )


ALLOWED_EXECUTABLE_PATHS = {
    "scripts/smoke_test.sh",
    "tests/fixtures/harbor/help-topic/solution/solve.sh",
    "tests/fixtures/harbor/help-topic/tests/test.sh",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "dist_dir",
        nargs="?",
        default="dist",
        help="Directory containing the core wheel and sdist",
    )
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    version, version_errors = _check_versions(root)
    errors = list(version_errors)
    errors.extend(_check_source_modes(root))
    if version:
        errors.extend(_check_core_artifacts(Path(args.dist_dir), root, version))
    if errors:
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print("Release artifact checks passed (core).")
    return 0


def _check_versions(root: Path) -> tuple[str, list[str]]:
    core_version = _first_match(root / "pyproject.toml", r'^version = "([^"]+)"')
    core_init = _first_match(
        root / "src" / "optpilot" / "__init__.py",
        r'^__version__ = "([^"]+)"',
    )
    contract = root / "src" / "optpilot" / "authoring" / "contract.json"
    try:
        authoring_version = json.loads(contract.read_text())["coreVersion"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return "", [f"Invalid desktop authoring contract: {error}"]
    versions = {
        "core pyproject": core_version,
        "core __init__": core_init,
        "desktop authoring contract": authoring_version,
    }
    missing = [name for name, value in versions.items() if not value]
    if missing:
        return "", [f"Missing version declaration(s): {', '.join(missing)}"]
    unique = sorted(set(versions.values()))
    if len(unique) != 1:
        details = ", ".join(f"{name}={value}" for name, value in versions.items())
        return "", [f"Version declarations are not synchronized: {details}"]
    return core_version, []


def _check_core_artifacts(dist_dir: Path, root: Path, version: str) -> list[str]:
    wheel, sdist, errors = _artifact_pair(dist_dir, "optpilot", version)
    expected_wheel = set(CORE_REQUIRED_WHEEL_ENTRIES)
    expected_sdist = set(CORE_REQUIRED_SDIST_ENTRIES)
    for source_root, wheel_prefix, sdist_prefix, suffix in (
        (root / "src" / "optpilot", "optpilot", "src/optpilot", ".py"),
        (
            root / "src" / "optpilot" / "schemas",
            "optpilot/schemas",
            "src/optpilot/schemas",
            ".json",
        ),
        (
            root / "src" / "optpilot" / "realm" / "migrations",
            "optpilot/realm/migrations",
            "src/optpilot/realm/migrations",
            ".sql",
        ),
    ):
        for source in source_root.rglob(f"*{suffix}"):
            if not source.is_file() or "__pycache__" in source.parts:
                continue
            relative = source.relative_to(source_root).as_posix()
            expected_wheel.add(f"{wheel_prefix}/{relative}")
            expected_sdist.add(f"{sdist_prefix}/{relative}")
    for source in (root / "src" / "optpilot" / "_starter" / "document_search").iterdir():
        if source.is_file() and source.suffix in {".py", ".json", ".yaml", ".md"}:
            expected_wheel.add("optpilot/_starter/document_search/" + source.name)
            expected_sdist.add("src/optpilot/_starter/document_search/" + source.name)
    if wheel:
        errors.extend(
            _check_wheel(
                wheel,
                required=expected_wheel,
                forbidden_prefixes=CORE_FORBIDDEN_WHEEL_PREFIXES,
                metadata_name="optpilot",
                version=version,
                required_entry_points=("optpilot = optpilot.cli:main",),
            )
        )
    if sdist:
        errors.extend(
            _check_sdist(
                sdist,
                required=expected_sdist,
                forbidden_prefixes=CORE_FORBIDDEN_SDIST_PREFIXES,
            )
        )
    return errors


def _artifact_pair(
    dist_dir: Path,
    distribution: str,
    version: str,
) -> tuple[Path | None, Path | None, list[str]]:
    errors: list[str] = []
    expected_wheel = dist_dir / f"{distribution}-{version}-py3-none-any.whl"
    expected_sdist = dist_dir / f"{distribution}-{version}.tar.gz"
    candidates = [
        *dist_dir.glob(f"{distribution}-*.whl"),
        *dist_dir.glob(f"{distribution}-*.tar.gz"),
    ]
    expected = {expected_wheel, expected_sdist}
    unexpected = sorted(path.name for path in candidates if path not in expected)
    if unexpected:
        errors.append(
            f"{dist_dir} contains stale or unexpectedly tagged {distribution} "
            f"artifact(s): {', '.join(unexpected)}"
        )
    if not expected_wheel.is_file():
        errors.append(f"Missing expected wheel: {expected_wheel}")
    if not expected_sdist.is_file():
        errors.append(f"Missing expected sdist: {expected_sdist}")
    return (
        expected_wheel if expected_wheel.is_file() else None,
        expected_sdist if expected_sdist.is_file() else None,
        errors,
    )


def _check_wheel(
    path: Path,
    *,
    required: set[str],
    forbidden_prefixes: tuple[str, ...],
    metadata_name: str,
    version: str,
    required_entry_points: tuple[str, ...],
    required_metadata: tuple[str, ...] = (),
) -> list[str]:
    errors: list[str] = []
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        names = {member.filename for member in members}
        errors.extend(_missing_entries(path, required, names))
        errors.extend(_archive_hygiene_errors(path, names, forbidden_prefixes))
        for member in members:
            mode = member.external_attr >> 16
            if (
                stat.S_ISREG(mode)
                and mode & 0o111
                and not _artifact_executable_path_allowed(member.filename)
            ):
                errors.append(
                    f"{path.name} contains unexpectedly executable file: "
                    f"{member.filename}"
                )
        dist_info = f"{metadata_name}-{version}.dist-info"
        metadata_path = f"{dist_info}/METADATA"
        entry_points_path = f"{dist_info}/entry_points.txt"
        license_path = f"{dist_info}/licenses/LICENSE"
        if license_path not in names:
            errors.append(f"{path.name} is missing {license_path}")
        if metadata_path not in names:
            errors.append(f"{path.name} is missing {metadata_path}")
        else:
            metadata = archive.read(metadata_path).decode("utf-8")
            for line in (
                f"Version: {version}",
                *required_metadata,
            ):
                if line not in metadata:
                    errors.append(f"{path.name} metadata is missing: {line}")
        if entry_points_path not in names:
            errors.append(f"{path.name} is missing {entry_points_path}")
        else:
            entry_points = archive.read(entry_points_path).decode("utf-8")
            for line in required_entry_points:
                if line not in entry_points:
                    errors.append(f"{path.name} entry points are missing: {line}")
    return errors


def _check_sdist(
    path: Path,
    *,
    required: set[str],
    forbidden_prefixes: tuple[str, ...],
) -> list[str]:
    errors: list[str] = []
    with tarfile.open(path) as archive:
        members = archive.getmembers()
        names = {_strip_sdist_root(member.name) for member in members}
        for member in members:
            normalized = _strip_sdist_root(member.name)
            if (
                member.isfile()
                and member.mode & 0o111
                and not _artifact_executable_path_allowed(normalized)
            ):
                errors.append(
                    f"{path.name} contains unexpectedly executable file: {normalized}"
                )
    errors.extend(_missing_entries(path, required, names))
    errors.extend(_archive_hygiene_errors(path, names, forbidden_prefixes))
    return errors


def _missing_entries(path: Path, required: set[str], actual: set[str]) -> list[str]:
    return [
        f"{path.name} is missing required entry: {name}"
        for name in sorted(required - actual)
    ]


def _archive_hygiene_errors(
    path: Path,
    names: set[str],
    forbidden_prefixes: tuple[str, ...],
) -> list[str]:
    errors: list[str] = []
    for name in sorted(names):
        normalized = name.lstrip("/")
        parts = normalized.split("/")
        if normalized.startswith(forbidden_prefixes):
            errors.append(f"{path.name} contains forbidden entry: {normalized}")
        if (
            "__pycache__" in parts
            or normalized.endswith((".pyc", ".pyo", ".DS_Store"))
            or normalized.startswith((".pytest_cache/", ".optpilot-ui/"))
        ):
            errors.append(f"{path.name} contains generated/local entry: {normalized}")
    return errors


def _strip_sdist_root(name: str) -> str:
    parts = name.lstrip("/").split("/", 1)
    return parts[1] if len(parts) == 2 else ""


def _first_match(path: Path, pattern: str) -> str:
    regex = re.compile(pattern, re.MULTILINE)
    match = regex.search(path.read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def _check_source_modes(root: Path) -> list[str]:
    """Check the mode git records, not the mode this filesystem reports.

    What ships and what another machine checks out is git's recorded mode.
    The working tree's own bits can differ for reasons that have nothing to do
    with the repository -- a network or sync-managed folder may report
    everything as executable -- and reading those produced a wall of failures
    about files git considers perfectly ordinary.
    """

    try:
        output = subprocess.check_output(
            ["git", "ls-files", "-sz"],
            cwd=root,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        return [f"Could not inspect tracked source modes: {exc}"]
    errors: list[str] = []
    recorded: dict[str, str] = {}
    for value in output.split(b"\0"):
        if not value:
            continue
        try:
            # "<mode> <object> <stage>\t<path>"
            meta, relative = value.decode("utf-8").split("\t", 1)
            mode = meta.split(" ", 1)[0]
        except ValueError:
            continue
        if (root / relative).exists():
            recorded[relative] = mode
    for relative, mode in sorted(recorded.items()):
        if mode == "120000":  # a symlink records its own mode; not our concern
            continue
        executable = mode == "100755"
        expected = relative in ALLOWED_EXECUTABLE_PATHS
        if executable and not expected:
            errors.append(f"Tracked non-script file is executable: {relative}")
        elif expected and not executable:
            errors.append(f"Tracked launch script is not executable: {relative}")
    missing = sorted(ALLOWED_EXECUTABLE_PATHS - set(recorded))
    for relative in missing:
        errors.append(f"Expected tracked launch script is missing: {relative}")
    return errors


if __name__ == "__main__":
    raise SystemExit(main())
