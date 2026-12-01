# Tune a synthetic inventory policy with Optuna

This example proposes two integer parameters for a reorder policy: the inventory
position at which to order, and the number of units to order. A small simulator
measures ordering, holding and lost-sales costs over 90 days. It is an illustrative
model with synthetic demand, not a calibrated supply-chain benchmark.

From the repository root, install the optional dependency and run:

```sh
uv sync --extra optuna
uv run --extra optuna optpilot validate catalog/optuna_inventory/optpilot.experiment.yaml
uv run --extra optuna python catalog/optuna_inventory/run.py --output /tmp/optpilot-inventory-demo
```

Choose a new output directory for each run. On Windows, replace `/tmp/...` with a
new directory under your temporary or working directory. The runner retains the
ledger, `summary.json`, `training.html`, and `holdout.html`. It never overwrites an
existing output directory. The example is source-checkout content; the optional
adapter is included in the Core wheel.

The training Study evaluates the fixed baseline and up to 16 proposals on three
demand scenarios. Each generator call receives only prior successful training
observations of `daily_cost`. It receives neither the evaluator's private demand
seeds, its evidence, nor the additional `fill_rate` metric. After five complete
candidate observations, TPE uses released measurements to guide proposals.

`run.py` selects the lowest mean training cost among candidates with all three
successful trials, then reviews that exact frozen candidate version on three
separate synthetic demand draws, alongside the original baseline. It does not
run a generator on holdout. If the baseline wins training, holdout evaluates that
version once rather than creating an artificial duplicate competitor.

The simulator holds demand fixed across policies for each instance. It uses the
private `demand_seed`, independently of the run seed, so repetitions of a given
instance would be duplicates, not new independent samples. The supplied Study
therefore uses one repetition. To change the training instance count or
repetitions, update `observations_per_candidate` in `search.py` at the same time.

Training-selected improvements are subject to selection bias. Holdout results
here describe three demand draws from the same synthetic family; they do not
establish statistical significance or real-world performance. Treat the scores
as a check that the adapter, frozen version selection and evaluation protocol
work together. Inspect failures and coverage before comparing means.

See [the Optuna adapter guide](../../docs/optuna.md) for supported search spaces,
feedback handling, deterministic seeds and dependency-version limits.
