"""Fixed tool providers and procedure integration for the bounded runners.

Only the concrete isolated JSON tool provider is admitted here. Arbitrary
Backend capability claims cannot authorize native code in the Core process.
"""

from collections.abc import Mapping
from pathlib import Path

from ._evaluation_executions import _binding, _description
from ._evaluation_store import fixed_definition
from ._experiment_store import database, encode
from .definition_resources import freeze_file
from .procedure_services import ProcedureService


def resolve_tool_backends(store, evaluation_version, runtime, providers):
    """Validate and freeze all tool routes before native runner startup."""
    if providers is None:
        return None
    if not isinstance(providers, Mapping):
        raise ValueError("Tool providers must map RuntimeSettings names to isolated providers.")
    if not providers:
        return None
    from . import _tool_execution
    from .docker_tool_backend import DockerToolBackend

    fixed = {}
    with database(store) as db:
        evaluation = fixed_definition(db, evaluation_version, "Evaluation")["spec"]
        if any(limit["meter"] != "trial_count" for limit in evaluation["budget"]["limits"]):
            raise ValueError("This tool runtime supports only empty budgets or trial_count limits.")
        for name, provider in providers.items():
            if not isinstance(name, str) or not name or name not in runtime["spec"]["backends"]:
                raise ValueError("Tool provider must identify a declared RuntimeSettings Backend.")
            if type(provider) is not DockerToolBackend:
                raise ValueError("Tool execution requires the concrete isolated DockerToolBackend.")
            binding, description = provider.binding(store), provider.describe()
            if encode(binding) != encode(runtime["spec"]["backends"][name]):
                raise ValueError("Tool provider differs from the fixed RuntimeSettings binding.")
            _description(description)
            _binding(db, binding, description)
            if not description["tools"]:
                raise ValueError("Tool provider declares no tools.")
            fixed[name] = {"binding": binding, "description": description}
    return {"format": "optpilot.tools.v1", "backends": fixed,
            "implementation": freeze_file(store, Path(_tool_execution.__file__))}


def check_tool_recovery(run, resolution):
    """A recovered Evaluation cannot acquire, lose or switch tool providers."""
    if run["admitted_at"] is not None and encode(run["resolution"].get("tools")) != encode(resolution):
        raise ValueError("Recovery tools differ from this Evaluation's fixed startup.")


class ToolProcedureService:
    def __init__(self, broker, resolution):
        self.broker, self.resolution = broker, resolution

    def definition(self):
        identity = {"type": "string", "minLength": 1}
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {"backend": identity, "tool": identity, "arguments": True},
                  "required": ["backend", "tool", "arguments"]}
        return ProcedureService(params_schema=schema, result_schema=True, handler=self.execute,
                                revision="tools-v1", binding={"tools": self.resolution})

    def execute(self, store, journal_id, params):
        # The broker revalidates the authenticated journal and exact permission
        # proof. Caller-provided params never replace the admitted request.
        if Path(store).resolve() != Path(self.broker.store).resolve():
            raise ValueError("Tool handler belongs to another store.")
        return self.broker.execute(journal_id)
