"""Authoring commands for fixed abstraction definitions and resources."""

from importlib import resources
import json
from pathlib import Path


def register(subparsers):
    definition = subparsers.add_parser(
        "definition", help="Validate new abstraction definitions without executing them"
    )
    actions = definition.add_subparsers(dest="definition_action", required=True)
    validate = actions.add_parser("validate", help="Validate a definition JSON document")
    validate.add_argument("path", type=Path)
    validate.add_argument("--json", action="store_true", help="Print structured validation issues")
    validate.add_argument("--store", type=Path, help="Also resolve fixed definitions and resources in this store")
    validate.set_defaults(handler=validate_command)
    schema = actions.add_parser("schema", help="Print a bundled definition schema")
    schema.add_argument("--name", choices=("definition", "common", "directory"), default="definition")
    schema.set_defaults(handler=schema_command)
    capabilities = actions.add_parser("capabilities", help="List implemented definition contract capabilities")
    capabilities.set_defaults(handler=capabilities_command)
    graph = actions.add_parser("graph", help="List verified definition versions and exact project dependencies")
    graph.add_argument("--store", type=Path, required=True)
    graph.add_argument("--limit", type=int, default=100)
    graph.add_argument("--cursor")
    graph.set_defaults(handler=graph_command)
    freeze = actions.add_parser("freeze", help="Save a file or directory as a fixed resource")
    freeze.add_argument("path", type=Path)
    freeze.add_argument("--store", type=Path, required=True)
    freeze.set_defaults(handler=freeze_command)
    save = actions.add_parser("save", help="Save a definition after checking fixed references")
    save.add_argument("path", type=Path)
    save.add_argument("--store", type=Path, required=True)
    save.add_argument("--id", dest="artifact_id", required=True)
    save.add_argument("--name")
    save.add_argument("--base", dest="base_version")
    save.add_argument("--summary", default="")
    save.set_defaults(handler=save_command)
    show = actions.add_parser("show", help="Read and verify a saved definition")
    show.add_argument("ref")
    show.add_argument("--store", type=Path, required=True)
    show.set_defaults(handler=show_command)
    bundle = actions.add_parser("bundle", help="Transfer fixed definitions and resources without execution")
    transfers = bundle.add_subparsers(dest="bundle_action", required=True)
    export = transfers.add_parser("export", help="Export the complete fixed dependency closure")
    export.add_argument("path", type=Path, help="New output ZIP file")
    export.add_argument("--store", type=Path, required=True)
    export.add_argument("--root", dest="roots", action="append", required=True, help="Fixed version ID; repeat for multiple roots")
    export.set_defaults(handler=bundle_command)
    inspect = transfers.add_parser("inspect", help="Verify an archive without importing or executing it")
    inspect.add_argument("path", type=Path)
    inspect.set_defaults(handler=bundle_command)
    restore = transfers.add_parser("import", help="Atomically import verified fixed definitions and resources")
    restore.add_argument("path", type=Path)
    restore.add_argument("--store", type=Path, required=True)
    restore.set_defaults(handler=bundle_command)
    conversion = actions.add_parser("convert-candidate", help="Convert fixed parameters from a saved legacy Candidate")
    conversion_actions = conversion.add_subparsers(dest="conversion_action", required=True)
    for action, help_text in (("preview", "Check a mapping and print the proposed Candidate"),
                              ("apply", "Save the reviewed Candidate as a fixed version")):
        command = conversion_actions.add_parser(action, help=help_text)
        command.add_argument("legacy_candidate", help="Fixed legacy Candidate version ID")
        command.add_argument("--legacy-task", required=True, help="Fixed legacy Task version ID")
        command.add_argument("--task", required=True, help="Fixed definition-v1 Task version ID")
        command.add_argument("--operation", required=True, help="Proactive operation on the target decision")
        command.add_argument("--id", dest="artifact_id", required=True, help="Artifact ID for the new Candidate")
        command.add_argument("--store", type=Path, required=True)
        if action == "apply":
            command.add_argument("--plan-id", required=True, help="Plan ID returned by preview")
        command.set_defaults(handler=convert_candidate_command)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON property: {key!r}.")
        result[key] = value
    return result


def _constant(value):
    raise ValueError(f"Not a finite JSON number: {value}.")


def _read_document(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object, parse_constant=_constant)


def validate_command(args):
    from .definition_validation import validate_definition_document
    from .schema_validation import ValidationIssue, ValidationResult

    try:
        document = _read_document(args.path)
        if args.store is not None:
            from .definition_store import validate_saved_definition

            result = validate_saved_definition(args.store, document)
        else:
            result = validate_definition_document(document)
    except (OSError, ValueError, UnicodeError) as error:
        result = ValidationResult(False, [ValidationIssue("$", str(error))])
    if args.json:
        print(json.dumps(dict(result.to_dict(), path=str(args.path)), ensure_ascii=False))
    elif result.valid:
        if args.store is None:
            print("Valid definition. References and runtime capabilities have not been resolved.")
        else:
            print("Valid definition and fixed dependencies. Runtime capabilities have not been checked.")
    else:
        for issue in result.errors:
            print(f"{issue.path}: {issue.message}")
    return 0 if result.valid else 1


def schema_command(args):
    name = {
        "definition": "definition-v1.schema.json",
        "common": "abstraction-common-v1.schema.json",
        "directory": "directory-manifest-v1.schema.json",
    }[args.name]
    print(resources.files("optpilot.schemas").joinpath(name).read_text(encoding="utf-8"))
    return 0


def capabilities_command(args):
    from .definition_validation import definition_capabilities

    print(json.dumps(definition_capabilities()))
    return 0


def graph_command(args):
    from .definition_store import definition_graph_page

    print(json.dumps(definition_graph_page(args.store, limit=args.limit, cursor=args.cursor), ensure_ascii=False))


def freeze_command(args):
    from .definition_resources import freeze_directory, freeze_file

    freeze = freeze_directory if args.path.is_dir() else freeze_file
    print(json.dumps(freeze(args.store, args.path), ensure_ascii=False))
    return 0


def save_command(args):
    from .definition_store import register_definition

    result = register_definition(
        args.store, _read_document(args.path), artifact_id=args.artifact_id,
        name=args.name, base_version=args.base_version, summary=args.summary,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def show_command(args):
    from .definition_store import read_definition

    print(json.dumps(read_definition(args.store, args.ref), ensure_ascii=False, indent=2))
    return 0


def bundle_command(args):
    from . import definition_bundle

    if args.bundle_action == "export":
        result = definition_bundle.export(args.store, args.roots, args.path)
    elif args.bundle_action == "inspect":
        result = definition_bundle.inspect(args.path)
    else:
        result = definition_bundle.import_bundle(args.path, args.store)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def convert_candidate_command(args):
    from . import legacy_candidate_conversion

    inputs = {"legacy_candidate": args.legacy_candidate, "legacy_task": args.legacy_task,
              "task": args.task, "operation": args.operation, "artifact_id": args.artifact_id}
    if args.conversion_action == "apply":
        result = legacy_candidate_conversion.apply(args.store, **inputs, plan_id=args.plan_id)
    else:
        result = legacy_candidate_conversion.preview(args.store, **inputs)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
