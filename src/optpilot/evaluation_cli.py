"""Offline archive commands for fixed Evaluation runs."""

import json
from pathlib import Path
import sys


def register(subparsers):
    evaluation = subparsers.add_parser("evaluation", help="Work with saved Evaluation results")
    actions = evaluation.add_subparsers(dest="evaluation_action", required=True)
    _register_bundle(actions, "bundle", report=True)
    _register_bundle(actions, "runtime-bundle", report=False)
    _register_ledger_archive(actions)
    _register_ledger_archive(actions, shared=True)
    archive = actions.add_parser("archive", help="Restore and inspect a sealed Evaluation archive offline")
    archive_actions = archive.add_subparsers(dest="archive_action", required=True)
    restore = archive_actions.add_parser("restore", help="Restore matching report and runtime bundles")
    restore.add_argument("--report", type=Path, required=True, help="Evaluation report ZIP")
    restore.add_argument("--runtime", type=Path, required=True, help="Evaluation runtime ZIP or shard directory")
    restore.add_argument("--destination", type=Path, required=True, help="New archive directory")
    restore.set_defaults(handler=archive_command)
    inspect = archive_actions.add_parser("inspect", help="Verify a restored archive and display its metadata")
    inspect.add_argument("path", type=Path, help="Restored archive directory")
    inspect.set_defaults(handler=archive_command)
    show = archive_actions.add_parser("show", help="Print verified report or runtime JSON")
    show.add_argument("path", type=Path, help="Restored archive directory")
    show.add_argument("--section", choices=("report", "runtime"), required=True)
    show.add_argument("--shard", type=int, help="Runtime shard number listed by inspect")
    show.set_defaults(handler=archive_command)


def _register_ledger_archive(actions, *, shared=False):
    name = "shared-ledger-archive" if shared else "ledger-archive"
    help_text = ("Transfer a closed pair of shared Callback Evaluation ledgers" if shared
                 else "Transfer an isolated, read-only Evaluation ledger")
    archive = actions.add_parser(name, help=help_text)
    transfers = archive.add_subparsers(dest="ledger_archive_action", required=True)
    for action, help_text in (
        ("preview", "Show the sealed run and eligible ledger scope"),
        ("export", "Export to a new private SQLite file"),
        ("inspect", "Verify a saved snapshot and show its run identity"),
        ("restore", "Recover a verified snapshot to a new standalone file"),
        ("report", "Read a frozen report revision from a verified snapshot"),
    ):
        command = transfers.add_parser(action, help=help_text)
        command.set_defaults(handler=ledger_archive_command, shared=shared)
        if action in ("preview", "export"):
            command.add_argument("--store", type=Path, required=True, help="Saved Evaluation ledger directory")
            if shared:
                command.add_argument("--run", nargs=2, action="append", required=True, metavar=("VERSION", "RUN_ID"),
                                     help="Explicit Evaluation version and sealed run; repeat for the two runs")
            else:
                command.add_argument("--evaluation-version", required=True)
                command.add_argument("--run-id", required=True)
        if action != "preview":
            command.add_argument("path", type=Path, help="Evaluation ledger snapshot file")
        if action == "export":
            command.add_argument("--include-private", action="store_true", help="Include the original ledger values")
        if action in ("inspect", "restore", "report"):
            command.add_argument("--sha256", required=True, help="SHA-256 recorded at export")
        if action == "restore":
            command.add_argument("--destination", type=Path, required=True, help="New standalone SQLite file")
        if action == "report":
            command.add_argument("--revision", type=int, required=True)
            if shared:
                command.add_argument("--run-id", required=True)


def ledger_archive_command(args):
    from . import evaluation_ledger_archive as archive

    action = args.ledger_archive_action
    if args.shared:
        if action == "preview":
            result = archive.preview_shared(args.store, args.run)
        elif action == "export":
            result = archive.export_shared(args.store, args.run, args.path, include_private=args.include_private)
        elif action == "restore":
            result = archive.restore_shared(args.path, args.destination, sha256=args.sha256)
        elif action == "report":
            result = archive.report_shared(args.path, sha256=args.sha256, run_id=args.run_id, revision=args.revision)
        else:
            result = archive.inspect_shared(args.path, sha256=args.sha256)
    elif action == "preview":
        result = archive.preview(args.store, args.evaluation_version, args.run_id)
    elif action == "export":
        result = archive.export(args.store, args.evaluation_version, args.run_id, args.path,
                                include_private=args.include_private)
    elif action == "restore":
        result = archive.restore(args.path, args.destination, sha256=args.sha256)
    elif action == "report":
        result = archive.report(args.path, sha256=args.sha256, revision=args.revision)
    else:
        result = archive.inspect(args.path, sha256=args.sha256)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _register_bundle(actions, name, *, report):
    bundle = actions.add_parser(
        name, help=("Archive a completed report from a sealed Evaluation" if report
                    else "Archive runtime evidence from a sealed Evaluation"),
    )
    transfers = bundle.add_subparsers(dest="bundle_action", required=True)
    evidence = "report" if report else "runtime evidence"
    for action, help_text in (
        ("preview", f"Show archive scope without {evidence} values"),
        ("export", f"Export the exact saved {evidence}"),
        ("inspect", "Verify an archive and display its metadata offline"),
        ("show", f"Print the verified {evidence} JSON"),
    ):
        command = transfers.add_parser(action, help=help_text)
        command.set_defaults(handler=bundle_command)
        if action in ("preview", "export"):
            command.add_argument("--store", type=Path, required=True, help="Saved Evaluation ledger directory")
            command.add_argument("--evaluation-version", required=True, help="Fixed Evaluation version ID")
            command.add_argument("--run-id", required=True, help="Sealed Evaluation run ID")
            if report:
                command.add_argument("--revision", type=int, required=True, help="Completed report revision")
            else:
                command.add_argument("--sharded", action="store_true",
                                     help="Use a directory with bounded execution evidence shards")
        if action == "export":
            command.add_argument("path", type=Path, help="New output ZIP file" if report else "New output ZIP or shard directory")
            command.add_argument("--include-private", action="store_true", help=f"Include exact {evidence} values")
        elif action in ("inspect", "show"):
            command.add_argument("path", type=Path, help=f"Evaluation {evidence} ZIP" if report else "Runtime ZIP or shard directory")
            if not report and action == "show":
                command.add_argument("--shard", type=int, help="Shard number listed by inspect")


def bundle_command(args):
    report = args.evaluation_action == "bundle"
    sharded = not report and (
        getattr(args, "sharded", False)
        or (args.bundle_action in ("inspect", "show") and args.path.expanduser().is_dir())
        or getattr(args, "shard", None) is not None
    )
    if report:
        from . import evaluation_report_bundle as bundle
    elif sharded:
        from . import evaluation_runtime_shards as bundle
    else:
        from . import evaluation_runtime_bundle as bundle

    if args.bundle_action == "show":
        if sharded:
            payload = bundle.read_shard(args.path, args.shard)
        else:
            payload = bundle.read(args.path)["result_json" if report else "evidence_json"]
        sys.stdout.buffer.write(payload)
        return 0
    if args.bundle_action == "inspect":
        result = bundle.inspect(args.path)
    else:
        selection = (args.store, args.evaluation_version, args.run_id)
        options = {"revision": args.revision} if report else {}
        if args.bundle_action == "preview":
            result = bundle.preview(*selection, **options)
        else:
            result = bundle.export(*selection, args.path, include_private=args.include_private, **options)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def archive_command(args):
    from . import evaluation_archive

    if args.archive_action == "show":
        if args.section == "report" and args.shard is not None:
            raise ValueError("A shard number can only be used with the runtime section.")
        data = evaluation_archive.read(args.path, shard=args.shard)
        if args.section == "report":
            sys.stdout.buffer.write(data["report"]["result_json"])
        else:
            evidence = data["runtime"].get("evidence_json")
            if evidence is None:
                raise ValueError("Choose a runtime shard with --shard using the inventory from inspect.")
            sys.stdout.buffer.write(evidence)
        return 0
    if args.archive_action == "inspect":
        result = evaluation_archive.inspect(args.path)
    else:
        result = evaluation_archive.restore(args.report, args.runtime, args.destination)
    print(json.dumps(result, ensure_ascii=False))
    return 0
