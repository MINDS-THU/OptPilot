"""Rebuild a scheduling study from the trusted Wafer Fab example project."""

from contextlib import contextmanager
import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory


@contextmanager
def model_copy(project):
    """Keep the imported Desktop files untouched when loading the sample model."""
    source, = Path(project).glob("sources/environments/*/project")
    with TemporaryDirectory() as directory:
        folder = copytree(source, Path(directory) / "model")
        name = json.loads((folder / "workbench.json").read_bytes())["name"]
        yield folder, name
