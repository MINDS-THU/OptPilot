"""Initialize an empty definition-v1 project."""

from __future__ import annotations

from pathlib import Path


def _empty_directory(destination):
    """Create or open an empty project directory without overwriting files."""
    path = Path(destination).expanduser()
    if path.is_symlink():
        raise ValueError("Choose a real directory, not a symbolic link.")
    path = path.absolute()
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise ValueError(
            f"Destination is not empty: {path}. Choose a new directory; existing files were not changed."
        )
    path.mkdir(parents=True, exist_ok=True)
    return path


def initialize(destination):
    """Start a definition-v1 project with an empty ledger and no example Task."""
    from ._experiment_store import database

    path = _empty_directory(destination)
    state = path / ".optpilot"
    state.mkdir()
    (state / "definition-v1").touch(exist_ok=False)
    (path / "definitions").mkdir()
    with database(state / "experiments"):
        pass
    return path


def register(commands):
    init = commands.add_parser("init", help="Create an empty definition-v1 project")
    init.add_argument("directory", type=Path, help="New or empty project directory")
    init.set_defaults(handler=initialize_command)


def initialize_command(args):
    path = initialize(args.directory)
    print(f"Created definition-v1 project at {path}")
    return 0
