# OptPilot

An optimization score is useful only when you can tell what produced it. The candidate, objective, evaluation cases, metric and run conditions all shape the result. Change one of them and a score may no longer support a fair comparison.

OptPilot makes those conditions explicit and keeps them with the observations, failures and evidence from each run. Review freezes the selected project versions before execution. The resulting record lets you inspect what was measured, compare candidates under shared conditions, and resume interrupted work without losing completed trials.

OptPilot Core is an open-source Python package and CLI for versioned experiments. Define the evaluation in `optpilot.experiment.yaml`, review the exact input versions, and use the CLI to run the evaluation and inspect its evidence.

Use Python 3.10 or newer to install Core. The first experiment walks through a comparison and shows how to trace a score to its inputs. [Installation](docs/installation.md) · [First experiment](docs/getting-started.md)

The [factory dispatch example](catalog/asteria_factory/) compares three rules in a simulated three-floor production facility on matched random seeds. It reports throughput and on-time delivery separately.

## What OptPilot records

- The exact saved versions selected for evaluation, so later source edits do not silently change a reviewed experiment.
- Per-trial inputs, metric values, failures and supporting evidence. A measured zero remains distinct from a missing score or failed attempt.
- Repetitions, retries and generated candidates under the same reviewed conditions. An interrupted run can resume with its original identity and completed trials.
- Resource requirements, reservations and usage receipts when an experiment needs registered resources.

The experiment author chooses representative cases and a grading contract that measures the intended objective.

## Execution options

Run trusted Python graders locally or on a registered SSH worker, use Harbor for Docker-backed agent evaluations, or record operator measurements. Core can also import external results with explicit bindings to reviewed versions and retain the source job and trial identities. [Choosing a runner](docs/capabilities.md)

## Learn more

[Project website](https://minds-thu.github.io/OptPilot/) · [Technical documentation](https://minds-thu.github.io/OptPilot/reference/) · [First experiment](docs/getting-started.md) · [Experiment model](docs/concepts.md) · [Configuration](docs/configuration.md) · [Contributing](docs/development.md)
