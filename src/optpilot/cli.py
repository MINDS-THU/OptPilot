"""OptPilot definition commands and offline example tools."""
import argparse
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from ._experiment_store import definitions_only


def build_parser():
    parser = argparse.ArgumentParser(prog="optpilot")
    from . import __version__
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    simcraft = commands.add_parser("simcraft", help="Register a trusted SimCraft model")
    actions = simcraft.add_subparsers(dest="simcraft_action", required=True)
    bind = actions.add_parser("register", help="Probe a trusted model and save its interface and environment together")
    bind.add_argument("--project", type=Path, default=Path("."))
    bind.add_argument("--store", type=Path, required=True)
    bind.add_argument("--name", required=True)
    bind.add_argument("--file", dest="files", action="append", default=[], type=Path,
                      help="Additional project-relative source or asset. Repeat for each file.")
    bind.set_defaults(handler=register_simcraft)
    from .definition_cli import register as register_definition
    register_definition(commands)
    from .evaluation_cli import register as register_evaluation
    register_evaluation(commands)
    from .diagnostics import register as register_diagnostics
    register_diagnostics(commands)
    if definitions_only(Path.cwd()):
        return parser
    from .experiment_cli import register
    register(commands)
    from .starter import register as register_starter
    register_starter(commands)
    validate = commands.add_parser("validate", help="Validate optpilot.experiment.yaml and authored Studies")
    validate.add_argument("path", type=Path)
    validate.add_argument("--json", action="store_true")
    validate.set_defaults(handler=validate_command)
    schema = commands.add_parser("schema", help="Print the current experiment JSON Schema")
    schema.set_defaults(handler=lambda args: print(Path(__file__).with_name("schemas").joinpath("experiment.schema.json").read_text()))
    return parser


def register_simcraft(args):
    from .simcraft import register_project

    with redirect_stdout(sys.stderr):
        result = register_project(args.project, args.store, files=args.files, name=args.name)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0


def validate_command(args):
    from .experiment import validate_manifest
    validate_manifest(args.path)
    print(json.dumps({"valid": True, "path": str(args.path)}) if args.json else "Valid experiment project.")
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        ledger = os.environ.get("OPTPILOT_EXPERIMENT_STORE")
        if (os.environ.get("OPTPILOT_PROJECT_FORMAT") == "definition-v1" and ledger
                and getattr(args, "store", None) is not None and args.store.resolve() != Path(ledger).resolve()):
            raise ValueError("Use the current project's OPTPILOT_EXPERIMENT_STORE.")
        return int(args.handler(args) or 0)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
