# Dispatch in the three-floor machining and assembly plant

This headless Core example compares vehicle dispatch rules in a three-floor
production and material-handling simulation. The model includes 13 mobile vehicles, 16 process
stations, three lifts, finite buffers, charging, machine faults, repair, and
quality rework. A Candidate chooses dispatch and charging actions every two
simulated seconds. Factory flow, lift scheduling, maintenance, and the other
native processes advance in the same model. The Desktop example uses a separate
model and its own 3D recordings.

## Run

Use Python 3.11 or newer and uv. The headless comparison runs with the
dependencies listed in `pyproject.toml`. Run these commands from the OptPilot
Core checkout.

```sh
uv sync --locked --project catalog/asteria_factory
uv run --locked --project catalog/asteria_factory optpilot validate catalog/asteria_factory/optpilot.experiment.yaml
uv run --locked --project catalog/asteria_factory optpilot experiment review --project catalog/asteria_factory --study compare-normal
```

Review prints the immutable study revision. Use its ID to launch the normal-
demand comparison with a unique run ID:

```sh
uv run --locked --project catalog/asteria_factory optpilot experiment run \
  --project catalog/asteria_factory --review REVIEW_ID --run-id asteria-normal-01
uv run --locked --project catalog/asteria_factory optpilot experiment detail asteria-normal-01 \
  --project catalog/asteria_factory
```

For the high-demand case, replace `compare-normal` with `compare-stress`, and
use a new review and run ID. Each Study compares three fixed Candidate programs
over five repetitions. OptPilot gives every Candidate the same seed for each
Instance and repetition. The two demand regimes are analyzed separately.

## Example results

The following results are from five matched-seed, one-hour trials per policy
and demand regime. Throughput is shipped lots per simulated hour. Ranges show
the minimum and maximum across the five trials. WIP is the mean at the end of
the episode. Each demand regime includes 15 completed trials, with five matched
seeds per policy.

| Demand | Policy | Throughput, mean (range) | On time, mean | Ending WIP, mean |
| --- | --- | ---: | ---: | ---: |
| Normal (1.0x) | Urgency-first | 16.6 (11-21) | 81.3% | 49.8 |
| Normal (1.0x) | Travel-first | 19.2 (5-33) | 92.8% | 47.2 |
| Normal (1.0x) | Balanced-service | 9.6 (2-21) | 90.8% | 56.8 |
| High (2.4x) | Urgency-first | 3.2 (2-4) | 90.0% | 141.8 |
| High (2.4x) | Travel-first | 4.0 (3-5) | 96.0% | 141.0 |
| High (2.4x) | Balanced-service | 3.8 (3-4) | 90.0% | 141.2 |

These are illustrative simulation outcomes, not a general policy ranking. The
normal-demand results vary substantially across seeds. Under high demand, the
model's inbound release limit is 160 jobs in process, and the observed ending
WIP is near that limit, so this is a saturation stress case rather than a
representative operating point. Other recorded KPIs include lateness, estimated
energy, congestion, buffer waiting, rework, and machine faults.

Run the focused policy tests with:

```sh
uv run --locked --project catalog/asteria_factory pytest -q catalog/asteria_factory/tests
```

## Candidate policies

All Candidates receive the same public observation and action mask. They can
assign an idle, compatible vehicle to one of the 16 oldest visible unassigned
tasks, request charging for an idle low-battery vehicle, or hold. The task
window is ordered by age, not deadline, so it does not preselect work for an
earliest-deadline policy.

- `urgency-first` ranks legal work lexicographically by job priority, remaining
  time to due date, task age, and estimated travel distance.
- `travel-first` minimizes estimated travel distance, then uses urgency as a
  tie-breaker.
- `balanced-service` uses a distance-to-urgency ratio to trade off those two
  objectives.

The comparison reports throughput as its primary metric. On-time delivery,
late shipments, work in progress, estimated energy, congestion, buffer waiting,
rework, and fault counts provide operational context. These are simulation
KPI comparisons, not a calibrated or statistically conclusive policy ranking.

## Model scope

The simulation is a queue, capacity, and kinematic model. Energy values are
authored estimates rather than electrical measurements. It does not model
rigid-body contact, certify collision avoidance, or represent measured plant
data. Use the results to demonstrate controlled policy evaluation in a
multi-resource production system, not to make industrial deployment claims.

The simulator source was adapted from the user's Asteria project with explicit
permission for public redistribution. Provenance, the package-specific changes,
and the Apache-2.0 notice are recorded alongside the source. See
`SOURCE_PROVENANCE.md` and `THIRD_PARTY_NOTICES.md`.
