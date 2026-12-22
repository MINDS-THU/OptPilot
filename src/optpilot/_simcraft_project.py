"""Explicitly trusted SimCraft imports and immutable Core registration."""

from contextlib import contextmanager
from hashlib import sha256
from importlib import import_module, metadata, util
from inspect import signature
import json
import os
from pathlib import Path, WindowsPath
import shutil
from tempfile import TemporaryDirectory

from .simcraft import SCHEMA, _Contract, _digest, _json


def _sdk_traversal_path(path):
    """Use an extended Win32 path for package walks after origin validation."""
    if not isinstance(path, WindowsPath):
        return path
    value = str(path)
    if value.startswith("\\\\?\\"):
        return path
    path = Path(os.path.abspath(path))
    value = str(path)
    drive = path.drive
    if drive.startswith("\\\\"):
        server_share = drive[2:].split("\\")
        if path.root != "\\" or len(server_share) != 2 or not all(server_share):
            raise ValueError("Expected a drive or UNC SDK package path")
        return Path("\\\\?\\UNC\\" + value[2:])
    if len(drive) == 2 and drive[1] == ":" and path.root == "\\":
        return Path("\\\\?\\" + value)
    raise ValueError("Expected a drive or UNC SDK package path")


def _sdk_identity():
    """Pin the actual installed wheel contents, not a project-supplied version."""
    distribution = metadata.distribution("simcraft-worlds")
    package = Path(distribution.locate_file("simcraft_worlds"))
    spec = util.find_spec("simcraft_worlds")
    if not spec or not spec.origin or Path(spec.origin).resolve() != (package / "__init__.py").resolve():
        raise ValueError("SimCraft must resolve to the installed simcraft-worlds distribution")
    traversal_package = _sdk_traversal_path(package)
    digest = sha256()
    # Match the standalone release probe's case-sensitive component order
    # even on filesystems whose native path comparisons ignore case.
    for path in sorted(traversal_package.rglob("*"),
                       key=lambda item: item.relative_to(traversal_package).parts):
        if path.is_file() and path.suffix != ".pyc":
            digest.update(path.relative_to(traversal_package.parent).as_posix().encode()
                          + b"\0" + sha256(path.read_bytes()).digest())
    return {"version": distribution.version, "sha256": digest.hexdigest()}


def _file(root, relative):
    relative = Path(relative)
    if relative.is_absolute() or not relative.parts or any(part.startswith(".") for part in relative.parts):
        raise ValueError(f"Expected a non-hidden project-relative filename: {relative}")
    path = root
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Symlinks are not supported in project files: {relative}")
    if not path.is_file():
        raise ValueError(f"Expected a regular project file: {relative}")
    return path


def _entry(root):
    from simcraft_worlds.workbench import project_runner

    _file(root, "workbench.json")
    # Reuse the SDK's module-name, application-loop and stdlib shadow checks.
    config = project_runner.load_project_config(root)
    module, function = project_runner._entrypoint(root, config)
    if function != "build" or module.split(".")[0] in ("optpilot", "simcraft_worlds"):
        raise ValueError("Expected a project entrypoint of the form module:build")
    base = Path(*module.split("."))
    entry = base.with_suffix(".py") if (root / base.with_suffix(".py")).is_file() else base / "__init__.py"
    _file(root, entry)
    if entry.name != "__init__.py" and (root / base / "__init__.py").exists():
        raise ValueError("Ambiguous project entrypoint")
    return module, entry


@contextmanager
def load_project(directory):
    """Keep SimCraft's scoped imports alive for lazy project imports during execution."""
    from simcraft_worlds.workbench import project_runner

    root = Path(directory).expanduser().resolve(strict=True)
    module, entry = _entry(root)
    with project_runner._project_imports(root, module):
        model = import_module(module)
        if not getattr(model, "__file__", None) or Path(model.__file__).resolve() != root / entry:
            raise ValueError("Entrypoint resolved outside the selected SimCraft project")
        for key in ("INTERFACE", "INITIAL_SCHEMA", "BINDING", "build", "finish"):
            if not hasattr(model, key):
                raise ValueError(f"SimCraft model must export {key}")
        signature(model.build).bind()
        signature(model.build).bind(None, external=True)
        signature(model.finish).bind(None)
        # The SDK's wire validator additionally resolves references in dormant
        # schema branches, offline, before a provider can be registered.
        from .sdk.protocol import _validator

        contract = _Contract(model)
        _validator(contract.document["initial_schema"])
        for validators in contract.operations.values():
            for validator in validators:
                _validator(validator.schema)
        for validator in contract.events.values():
            _validator(validator.schema)
        yield model


def register_project(directory, store, *, files, name):
    """Stage only named files. Validate the staged copy, then freeze its actual bytes."""
    from .callback_adapter_runtime import resolve_callback_host
    from .definition_resources import freeze_directory
    from ._experiment_store import database, transaction
    from .definition_store import _definition_record, _save_definition_record
    from ._simcraft_callback import build_external

    if isinstance(files, (str, bytes, Path)):
        raise TypeError("files must be an iterable of relative filenames")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A project name is required")
    sdk = _sdk_identity()
    root = Path(directory).expanduser().resolve(strict=True)
    _, entry = _entry(root)
    selected = {Path("workbench.json"), entry, *(Path(item) for item in files)}
    playback_view = json.loads(_file(root, "workbench.json").read_bytes()).get("playback_view")
    if playback_view is not None:
        if not isinstance(playback_view, str) or Path(playback_view).suffix.lower() != ".html":
            raise ValueError("Expected playback_view to name a project-relative HTML file")
        selected.add(Path(playback_view))
    for parent in entry.parents:
        if parent.parts and (root / parent / "__init__.py").exists():
            selected.add(parent / "__init__.py")
    with TemporaryDirectory(prefix="optpilot-simcraft-") as temp:
        source = Path(temp) / "source"
        project = source / "project"
        for relative in sorted(selected):
            original = _file(root, relative)
            target = project / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
        # A trusted build can still produce logs and caches. Never include its
        # generated files or in-place edits in an imported source directory.
        probe = shutil.copytree(project, Path(temp) / "probe")
        with load_project(probe) as model:
            contract = _Contract(model)
            # Probe the standalone entrypoint and the external gateway before
            # recording any definitions. Both must work from the staged files.
            model.build().close()
            build_external(model, contract, None).close()
        provenance = {"simcraft": sdk, "contract_sha256": _digest(contract.document)}
        (source / "binding.json").write_text(_json(provenance), encoding="utf-8")
        (source / "provider.py").write_text(
            "from optpilot._simcraft_project import serve\nraise SystemExit(serve())\n", encoding="utf-8")
        program = {"command": ["python", "provider.py"], "options_schema": {"type": "null"},
                   "source": freeze_directory(store, source)}
    # Readers must see the complete pair or neither version, even on a name conflict.
    with database(store) as db, transaction(db):
        # The same interface registered through a different deployment must
        # retain its fixed ID. Only the implementation gets a display label.
        interface = _save_definition_record(db, _definition_record(
            contract.document["interface"], name + ":interface", None,
        ))["ref"]
        environment = _save_definition_record(db, _definition_record({
            "$schema": SCHEMA, "kind": "Environment", "spec": {
                "environment_interface": interface, "implementation": program,
                "mode": "create", "config": {}, "backends": {},
            },
        }, name + ":environment", name))["ref"]
    resolution = resolve_callback_host(store, environment, deployment=provenance,
                                       initialization_schema=contract.document["initial_schema"])
    return {"environment": environment, "interface": interface, "resolution": resolution}


def serve():
    """Launched in a CallbackAdapterHost from the immutable Environment program."""
    from ._callback_adapter_host import main
    from ._simcraft_callback import SimCraftCallback

    expected = json.loads(Path("binding.json").read_text(encoding="utf-8"))
    # Standalone projects pin the SDK here. Desktop checks the selected
    # deployment before launching a provider so model identity stays portable.
    if "simcraft" in expected and _sdk_identity() != expected["simcraft"]:
        raise RuntimeError("Installed SimCraft SDK differs from the registered project")
    with load_project("project") as model:
        provider = SimCraftCallback(model)
        # Optional hooks are part of the same frozen, trusted Environment as the model.
        extension = Path("project/measurement_capture.py")
        if extension.is_file():
            from runpy import run_path
            from types import SimpleNamespace
            provider.capture_source = SimpleNamespace(**run_path(str(extension)))
        if _digest(provider.contract.document) != expected["contract_sha256"]:
            raise RuntimeError("SimCraft project contract changed after registration")
        try:
            return main(provider)
        finally:
            provider.close()
