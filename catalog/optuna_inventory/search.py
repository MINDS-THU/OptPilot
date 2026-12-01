"""The wrapper is frozen with the Generator; Optuna's version is in its receipt."""

from optpilot.optuna_generator import propose as optuna_propose


def propose(context):
    return optuna_propose(
        context,
        metric="daily_cost",
        direction="minimize",
        observations_per_candidate=3,  # Three training instances, one repetition.
        n_startup_trials=5,
    )
