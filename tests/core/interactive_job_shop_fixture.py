"""Author real frozen callback Environment resources for integration tests."""

import importlib.util
import json
from pathlib import Path
import shutil
import tempfile

from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "definition-v1" / "interactive-job-shop"
INTERFACE = json.loads((FIXTURE / "interface.json").read_text())
INITIAL = json.loads((FIXTURE / "initial.json").read_text())
INITIALIZATION_SCHEMA = json.loads((FIXTURE / "initialization-schema.json").read_text())


def model_class():
    spec = importlib.util.spec_from_file_location("interactive_job_shop_model", FIXTURE / "environment" / "model.py")
    module = importlib.util.module_from_spec(spec)
    exec(compile((FIXTURE / "environment" / "model.py").read_bytes(), str(spec.origin), "exec"), module.__dict__)
    return module.JobShopModel


def register_interactive_environment(store):
    def save(kind, value, name):
        return register_definition(store, {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": value}, artifact_id=name)["ref"]
    with tempfile.TemporaryDirectory() as temporary:
        for name in ("adapter.py", "model.py"):
            shutil.copy2(FIXTURE / "environment" / name, Path(temporary) / name)
        source = freeze_directory(store, temporary)
    program = {"source": source, "command": ["python3", "adapter.py"],
               "options_schema": {"type": "null"}}
    interface = save("EnvironmentInterface", INTERFACE, "interactive-job-shop-interface")
    environment = save("Environment", {"environment_interface": interface, "implementation": program,
        "mode": "create", "config": {}, "backends": {}}, "interactive-job-shop-environment")
    return {"environment": environment, "interface": interface, "program": program,
            "initial": INITIAL, "initialization_schema": INITIALIZATION_SCHEMA}
