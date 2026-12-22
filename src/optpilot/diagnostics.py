"""Read-only diagnostics with separately requested, bounded service probes."""

from __future__ import annotations

from contextlib import closing
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import stat
import sys
import time


def database_check(path, schema):
    from ._database_migrations import DatabaseSchemaError, validate_schema

    if not path.exists():
        return {"name": schema.name, "status": "info", "message": "Not created yet; no action needed."}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            deadline = time.monotonic() + 5
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            result = db.execute("PRAGMA quick_check(1)").fetchone()[0]
            if result != "ok":
                raise ValueError("SQLite integrity check failed. Preserve a backup before repair.")
            current = validate_schema(db, schema)
        return {
            "name": schema.name,
            "status": "warning" if current < schema.version else "ok",
            "schemaVersion": current,
            "supportedVersion": schema.version,
            "message": "Upgrade will run on next normal use; close older clients first."
            if current < schema.version
            else "Schema and SQLite integrity checks passed.",
        }
    except DatabaseSchemaError as error:
        return {"name": schema.name, "status": "error", "message": str(error)}
    except (sqlite3.Error, RuntimeError, ValueError, OSError):
        # SQLite/OS errors may embed private paths or user-defined schema text.
        return {
            "name": schema.name,
            "status": "error",
            "message": "Cannot read or validate this database. Check permissions and preserve a backup before repair.",
        }


def probe_docker():
    from ._worker_process import run_process

    check = {"name": "docker-service", "status": "error"}
    executable = shutil.which("docker")
    if executable is None:
        return {
            **check,
            "code": "not-installed",
            "message": "Docker command not found. Install it only if this runner needs it.",
        }
    try:
        # The selected Docker context may be remote. The explicit CLI option
        # authorizes this connection; no default diagnostic calls this helper.
        reply = run_process(
            [executable, "version", "--format", "{{.Server.Version}}"],
            timeout=10,
            stdout_limit=4096,
            stderr_limit=4096,
        )
        if reply.returncode or not reply.stdout.strip():
            return {
                **check,
                "code": "unavailable",
                "message": "Docker Engine did not respond. Check its selected context, daemon and access permissions locally.",
            }
        return {
            **check,
            "status": "ok",
            "code": "ready",
            "message": "Docker Engine responded in the selected context. No images were pulled or containers started.",
        }
    except TimeoutError:
        return {
            **check,
            "code": "timeout",
            "message": "Docker Engine check timed out after 10 seconds. Check the selected context locally.",
        }
    except (OSError, ValueError):
        return {
            **check,
            "code": "probe-failed",
            "message": "Docker check could not complete. Inspect Docker locally; command output is omitted from this report.",
        }


def probe_ssh(identifier):
    from ._active_schemas import SSH_TARGET_SCHEMA
    from ._database_migrations import validate_schema
    from .experiment_resources import registry_directory
    from .experiment_ssh import _invoke

    check = {"name": "ssh-service", "status": "error"}
    path = registry_directory() / "ssh-targets.sqlite3"
    try:
        # Avoid the normal target accessor: that accessor owns schema upgrades.
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            validate_schema(db, SSH_TARGET_SCHEMA)
            target = db.execute(
                "SELECT id,name,host,python FROM targets WHERE id=?", (identifier,)
            ).fetchone()
        if target is None:
            return {
                **check,
                "code": "unknown-target",
                "message": "SSH target is not registered. Register and verify its host alias locally.",
            }
        reply = _invoke(dict(target), "probe")
        if reply.get("state") != "ready":
            raise ValueError("Unexpected SSH response")
        return {
            **check,
            "status": "ok",
            "code": "ready",
            "message": "Registered remote Python responded using noninteractive SSH and strict host-key verification. No experiment was submitted.",
        }
    except TimeoutError:
        return {
            **check,
            "code": "timeout",
            "message": "SSH check timed out. Check network access and the registered Python command locally.",
        }
    except (sqlite3.Error, RuntimeError, OSError, ValueError):
        return {
            **check,
            "code": "unavailable",
            "message": "SSH check could not complete. Check the target registration, trusted host key, noninteractive credentials and remote Python locally.",
        }


def _project_ledger(root, schema, *, definition, workbench):
    store = root / ".optpilot" / "experiments"
    path = store / "experiments.sqlite3"
    if workbench:
        try:
            # Desktop will refuse a linked ledger, including any linked sidecars.
            files = [path.with_name(path.name + ext) for ext in ("", "-wal", "-shm", "-journal")]
            for item in (store.parent, store, *files):
                try:
                    info = item.lstat()
                except FileNotFoundError:
                    continue
                if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                    raise ValueError
                if item in (store.parent, store):
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
            if not path.exists():
                if not store.exists() or all(p.name == ".DS_Store" for p in store.iterdir()):
                    return {
                        "name": schema.name,
                        "stage": "commit",
                        "status": "info",
                        "code": "uninitialized",
                        "message": "No ledger yet. A first save can initialize an empty store.",
                    }
                return {
                    "name": schema.name,
                    "stage": "commit",
                    "status": "error",
                    "code": "ledger_missing",
                    "message": "The ledger is missing from a nonempty store. Restore it before saving.",
                }
        except (OSError, ValueError):
            return {
                "name": schema.name,
                "stage": "commit",
                "status": "error",
                "code": "invalid-ledger",
                "message": "Check permissions and restore an unlinked project ledger before saving.",
            }
    elif definition and not path.is_file():
        return {
            "name": schema.name,
            "status": "error",
            "message": "Definition-v1 ledger is missing. Check the project folder and its backups.",
        }
    return database_check(path, schema)


def inspect(project=None, *, docker=False, ssh_target=None, simcraft=False):
    from . import __version__
    from ._active_schemas import EXPERIMENT_SCHEMA, RESOURCE_SCHEMA, SSH_TARGET_SCHEMA
    from .experiment_resources import registry_directory

    checks = [
        {
            "name": "python",
            "status": "ok" if sys.version_info >= (3, 10) else "error",
            "message": platform.python_version(),
        },
        {"name": "sqlite", "status": "ok", "message": sqlite3.sqlite_version},
    ]
    for name in ("jsonschema", "PyYAML", "referencing"):
        try:
            checks.append({"name": name, "status": "ok", "message": version(name)})
        except PackageNotFoundError:
            checks.append(
                {"name": name, "status": "error", "message": "Missing required package. Reinstall OptPilot."}
            )
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("SELECT json_valid('{}')").fetchone()
        except sqlite3.Error:
            checks.append(
                {"name": "sqlite-json", "status": "error", "message": "SQLite JSON functions are required."}
            )
    root = Path(project).expanduser().absolute() if project is not None else None
    workbench = root is not None and os.path.lexists(root / "workbench.json")
    if workbench or simcraft:
        from ._simcraft_diagnostics import workbench_checks

        checks.extend(workbench_checks(root, physics=simcraft))
    else:
        checks.append(
            {
                "name": "simcraft-scope",
                "status": "info",
                "code": "not-requested",
                "message": "SimCraft readiness untested. Use --simcraft for physics packages "
                "or --project with a workbench directory.",
            }
        )
    if root is not None:
        is_definition_project = (root / ".optpilot" / "definition-v1").is_file()
        if is_definition_project:
            checks.append(
                {
                    "name": "project-definition",
                    "status": "ok",
                    "message": "Definition-v1 project marker found.",
                }
            )
        elif not workbench:
            has_manifest = (root / "optpilot.experiment.yaml").is_file()
            checks.append(
                {
                    "name": "project-manifest",
                    "status": "ok" if has_manifest else "error",
                    "message": "Manifest found (not executed)."
                    if has_manifest
                    else "No project marker or optpilot.experiment.yaml found. Select an existing project or use optpilot init.",
                }
            )
        existing = root
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        checks.append(
            {
                "name": "project-access",
                "status": "ok" if os.access(existing, os.W_OK) else "warning",
                "message": "OS reports write access; no files were written."
                if os.access(existing, os.W_OK)
                else "OS reports no write access. Check folder permissions.",
            }
        )
        checks.append(
            _project_ledger(root, EXPERIMENT_SCHEMA, definition=is_definition_project, workbench=workbench)
        )
    registry = registry_directory()
    for filename, schema in (
        ("resources.sqlite3", RESOURCE_SCHEMA),
        ("ssh-targets.sqlite3", SSH_TARGET_SCHEMA),
    ):
        checks.append(database_check(registry / filename, schema))
    for name in ("docker", "harbor", "ssh"):
        checks.append(
            {
                "name": name,
                "status": "info",
                "available": shutil.which(name) is not None,
                "message": "Command found; service/authentication not tested."
                if shutil.which(name)
                else "Optional command not on PATH. Needed only for its corresponding runner.",
            }
        )
    if docker:
        checks.append(probe_docker())
    if ssh_target is not None:
        checks.append(probe_ssh(ssh_target))
    return {
        "schema": "optpilot.diagnostics.v1",
        "coreVersion": __version__,
        "platform": {"system": platform.system(), "machine": platform.machine()},
        "ok": not any(check["status"] == "error" for check in checks),
        "checks": checks,
        "requestedServiceProbes": [
            name for name, enabled in (("docker", docker), ("ssh", ssh_target is not None)) if enabled
        ],
    }


def register(commands):
    command = commands.add_parser(
        "doctor",
        help="Check local prerequisites and existing stores without executing code or migrating data",
    )
    command.add_argument(
        "--project", type=Path, help="Optionally inspect this project and its experiment ledger"
    )
    command.add_argument(
        "--json",
        action="store_true",
        help="Print a reviewable diagnostic report (no credentials/environment dump)",
    )
    command.add_argument(
        "--simcraft",
        action="store_true",
        help="Check the SimCraft physics packages in this Python and any selected project's workbench.json",
    )
    command.add_argument(
        "--probe-docker",
        action="store_true",
        help="Explicitly contact Docker Engine in the current context (which may be remote); do not start containers",
    )
    command.add_argument(
        "--probe-ssh",
        metavar="TARGET_ID",
        help="Explicitly test a registered SSH target using its configured credentials and Python; do not run an experiment",
    )
    command.set_defaults(handler=dispatch)


def dispatch(args):
    project = args.project
    if project is None and os.path.lexists(Path.cwd() / "workbench.json"):
        project = Path.cwd()
    report = inspect(project, docker=args.probe_docker, ssh_target=args.probe_ssh, simcraft=args.simcraft)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"OptPilot {report['coreVersion']} · {report['platform']['system']}")
        for check in report["checks"]:
            print(f"[{check['status']}] {check['name']}: {check['message']}")
        print(
            "Requested service checks used their configured connections; raw output, host names and credentials are omitted."
            if report["requestedServiceProbes"]
            else "No project code, remote services or credentials were accessed."
        )
    return int(not report["ok"])
