"""Optional, stateless Optuna adapter for the native parameter-generator protocol.

Only released feedback enters the in-memory study. OptPilot remains responsible
for execution, retries, frozen candidates and retained evidence.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
import math
from statistics import mean


def _optuna():
    try:
        import optuna
    except ImportError as error:
        raise ImportError(
            "This generator requires the optional dependency: pip install 'optpilot[optuna]'"
        ) from error
    return optuna


def _positive_integer(value, name, *, zero=False):
    if type(value) is not int or value < (0 if zero else 1):
        raise ValueError(f"{name} must be {'a nonnegative' if zero else 'a positive'} integer.")


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _distributions(schema, optuna):
    if not isinstance(schema, dict) or not schema:
        raise ValueError("The decision schema must contain at least one parameter.")
    result = {}
    for name, definition in sorted(schema.items()):
        if not isinstance(name, str) or not name or not isinstance(definition, dict):
            raise ValueError("Parameter names and definitions must be valid mappings.")
        kind = definition.get("valueType")
        # Fail explicitly rather than silently ignoring extra search semantics.
        supported = {"valueType", "default", "description"}
        supported.update(
            {"min", "max"} if kind in ("int", "float") else {"values"} if kind == "categorical" else ()
        )
        if set(definition) - supported:
            raise ValueError(f"Unsupported Optuna parameter options for {name}.")
        if kind in ("int", "float"):
            low, high = definition.get("min"), definition.get("max")
            if not _finite(low) or not _finite(high) or low > high:
                raise ValueError(f"{name} requires finite min/max bounds with min <= max.")
            if kind == "int":
                if type(low) is not int or type(high) is not int:
                    raise ValueError(f"{name} requires integer bounds.")
                result[name] = optuna.distributions.IntDistribution(low, high)
            else:
                result[name] = optuna.distributions.FloatDistribution(low, high)
        elif kind in ("categorical", "bool"):
            choices = [False, True] if kind == "bool" else definition.get("values")
            if not isinstance(choices, list) or not choices:
                raise ValueError(f"{name} requires nonempty categorical values.")
            for index, choice in enumerate(choices):
                if (choice is not None and type(choice) not in (str, int, float, bool)) or (
                    type(choice) in (int, float) and not _finite(choice)
                ):
                    raise ValueError(f"{name} choices must be finite JSON scalar values.")
                if choice in choices[:index]:
                    raise ValueError(
                        f"{name} choices must not contain duplicate or numerically equal values."
                    )
            result[name] = optuna.distributions.CategoricalDistribution(choices)
        else:
            raise ValueError(f"Optuna adapter does not support parameter type {kind!r} for {name}.")
    return result


def _parameters(value, schema):
    """Validate without coercion (in particular, booleans are not integers)."""
    if not isinstance(value, dict) or set(value) != set(schema):
        return False
    for name, definition in schema.items():
        item, kind = value[name], definition["valueType"]
        if kind in ("int", "float"):
            if not _finite(item) or (kind == "int" and type(item) is not int):
                return False
            if not definition["min"] <= item <= definition["max"]:
                return False
        elif kind == "bool":
            if type(item) is not bool:
                return False
        elif not any(type(item) is type(choice) and item == choice for choice in definition["values"]):
            return False
    return True


def _completed_trials(feedback, schema, metric, expected, distributions, optuna):
    if not isinstance(feedback, list):
        raise ValueError("Generator feedback must be a list.")
    groups, seen = defaultdict(list), set()
    for row in feedback:
        if not isinstance(row, dict):
            raise ValueError("Generator feedback rows must be objects.")
        trial_id, candidate_id = row.get("trialId"), row.get("candidateVersionId")
        if (
            not isinstance(trial_id, str)
            or not trial_id
            or not isinstance(candidate_id, str)
            or not candidate_id
        ):
            raise ValueError("Feedback must identify each trial and frozen candidate version.")
        if trial_id in seen:
            raise ValueError("Duplicate feedback trial ID; refusing to weight the same observation twice.")
        seen.add(trial_id)
        groups[candidate_id].append(row)
    completed, coverage = [], None
    for candidate_id, rows in sorted(groups.items()):
        # Failed trials are absent in Core's native feedback. An incomplete
        # candidate must not receive an optimistic mean over its successes.
        if len(rows) != expected:
            continue
        params, scores, instances = rows[0].get("value"), [], []
        if not _parameters(params, schema):
            continue
        invalid = False
        for row in sorted(rows, key=lambda item: item["trialId"]):
            metrics = row.get("metrics")
            score = metrics.get(metric) if isinstance(metrics, dict) else None
            instance = row.get("instanceVersionId")
            if (
                row.get("state", "succeeded") != "succeeded"
                or row.get("format") != "parameters"
                or row.get("value") != params
                or not _parameters(row.get("value"), schema)
                or not _finite(score)
                or not isinstance(instance, str)
                or not instance
            ):
                invalid = True
                break
            scores.append(score)
            instances.append(instance)
        if invalid:
            continue
        current_coverage = Counter(instances)
        if coverage is not None and current_coverage != coverage:
            raise ValueError(
                "Complete candidates have different instance coverage; refusing an unmatched comparison."
            )
        coverage = current_coverage
        completed.append(
            optuna.trial.create_trial(
                params=dict(params),
                distributions=distributions,
                value=mean(scores),
                user_attrs={"candidateVersionId": candidate_id, "observations": expected},
            )
        )
    return completed


def propose(context, *, metric, direction, observations_per_candidate, n_startup_trials=10):
    """Return one parameter mapping, or [] when no proposal budget remains.

    ``observations_per_candidate`` must equal the reviewed instance count times
    repetitions. Incomplete, nonfinite and incompatible feedback is omitted,
    never converted to zero or a penalty. One complete candidate version is one
    Optuna trial, with its mean over all observations as the single objective.

    This intentionally reconstructs a fresh study for every call. The seed is a
    stable hash of the Study seed and generatedCount; reproducibility requires
    the same feedback, configuration and Optuna version, not a continuously
    running Optuna study's RNG sequence. No storage URL or project path is read.
    """
    if not isinstance(context, dict):
        raise ValueError("Generator context must be an object.")
    _positive_integer(observations_per_candidate, "observations_per_candidate")
    _positive_integer(n_startup_trials, "n_startup_trials", zero=True)
    _positive_integer(context.get("generatedCount"), "generatedCount", zero=True)
    _positive_integer(context.get("remainingBudget"), "remainingBudget", zero=True)
    if type(context.get("seed")) is not int:
        raise ValueError("The Study seed must be an integer.")
    if not isinstance(metric, str) or not metric or direction not in ("minimize", "maximize"):
        raise ValueError("Specify one metric and an explicit minimize/maximize direction.")
    tasks = context.get("tasks")
    if not isinstance(tasks, list) or len(tasks) != 1:
        raise ValueError("The Optuna adapter requires exactly one native parameter Task.")
    contract = tasks[0].get("decisionContract", {}) if isinstance(tasks[0], dict) else {}
    if (
        not isinstance(contract, dict)
        or contract.get("format") != "parameters"
        or contract.get("constraints")
    ):
        raise ValueError("The Optuna adapter supports unconstrained parameter decisions only.")
    optuna = _optuna()
    schema = contract.get("schema")
    distributions = _distributions(schema, optuna)
    if context["remainingBudget"] == 0:
        return []
    seed_bytes = json.dumps(["optpilot.optuna.v1", context["seed"], context["generatedCount"]]).encode()
    seed = int.from_bytes(hashlib.sha256(seed_bytes).digest()[:4], "big")
    sampler = optuna.samplers.TPESampler(
        seed=seed,
        n_startup_trials=n_startup_trials,
        multivariate=False,
        constant_liar=False,
    )
    study = optuna.create_study(direction=direction, sampler=sampler)
    study.add_trials(
        _completed_trials(
            context.get("feedback"),
            schema,
            metric,
            observations_per_candidate,
            distributions,
            optuna,
        )
    )
    return dict(study.ask(fixed_distributions=distributions).params)
