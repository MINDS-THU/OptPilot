"""Static preflight for a fixed Evaluation and independent RuntimeSettings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._batch_support import _validate_support_snapshot, local_batch_budget_meters
from ._experiment_store import read_database
from .definition_store import _validate_runtime_settings
from .schema_validation import ValidationIssue, ValidationResult


def preflight_evaluation(
    store: str | Path, evaluation_ref: str, runtime: Any, *, profile: str, environment: str | None = None,
) -> dict:
    """Check declaration links and the selected baseline runner's static scope.

    ``batch`` and ``interaction`` describe their baseline runner profiles.
    Optional provider capabilities need deployment-time verification. The
    check reads one existing ledger snapshot and starts no providers or runs.
    ``None`` lets the profile infer the Environment when exactly one is
    declared. An explicit Environment name may be the empty string.

    A failed declaration or link check leaves ``support`` as ``None``.
    The issue paths identify Evaluation, RuntimeSettings or profile inputs.
    A passing support result does not verify native readiness.
    """
    try:
        with read_database(store) as db:
            document, validation = _validate_runtime_settings(db, runtime, evaluation_ref)
            support = None
            if validation.valid:
                if profile not in ("batch", "interaction"):
                    support = ValidationResult(False, [ValidationIssue("$.profile", "Choose batch or interaction.")])
                else:
                    from ._local_interaction import local_budget_meters
                    from ._local_generator import has_generators, static_errors

                    generator = profile == "interaction" and has_generators(db, document["spec"])
                    generator_errors = static_errors(db, document["spec"], runtime, environment) if generator else []
                    budget_meters = (local_budget_meters(db, document["spec"], runtime, environment)
                                     if profile == "interaction" else
                                     local_batch_budget_meters(db, document["spec"], runtime, environment))
                    support = _validate_support_snapshot(
                        db, document, environment=environment, interactive=profile == "interaction",
                        budget_meters=budget_meters, generator_provider=generator and not generator_errors,
                    )
                    if generator_errors:
                        support = ValidationResult(False, [*support.errors, *[
                            ValidationIssue(item["path"], item["message"]) for item in generator_errors]])
    except FileNotFoundError as error:
        validation = ValidationResult(False, [ValidationIssue("$.evaluation", str(error))])
        support = None
    return {"validation": validation.to_dict(), "support": support.to_dict() if support is not None else None}
