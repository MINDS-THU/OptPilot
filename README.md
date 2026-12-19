# OptPilot

**Compare solutions under the same conditions and inspect the trial behind each result.**

[![Core CI](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml/badge.svg)](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/optpilot)](https://pypi.org/project/optpilot/)
[![Core license: Apache-2.0](https://img.shields.io/badge/Core_license-Apache--2.0-blue.svg)](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE)

English · [简体中文](https://github.com/MINDS-THU/OptPilot/blob/main/README.zh-CN.md)

[Website](https://minds-thu.github.io/OptPilot/) · [Documentation](https://minds-thu.github.io/OptPilot/reference/) · [Desktop downloads](https://github.com/MINDS-THU/OptPilot/releases/latest) · [Roadmap](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md)

OptPilot Core is a Python library and command-line tool for testing programs, policies and parameter settings. It records the exact candidate, case and grader versions alongside each trial’s measurements, failures and evidence. Desktop is a separate workspace for project files, assistant conversations and recorded results.

## Run a factory dispatch comparison

In the Three-floor Machining & Assembly Plant model, a free vehicle can take the nearest pickup or travel farther for urgent work. The headless example compares three dispatch rules at normal demand. Each rule gets the same five seeds; all 15 trials in the recorded run completed.

| Dispatch rule | Shipped lots per hour, mean (range) | On-time shipments, mean |
| --- | ---: | ---: |
| Urgency first | 16.6 (11–21) | 81.32% |
| Travel first | 19.2 (5–33) | 92.83% |
| Balanced service | 9.6 (2–21) | 90.84% |

Travel first had the highest mean throughput and the widest observed range. Five seeds in one simulated demand setting are enough to show that tradeoff, but not to establish a general policy ranking.

Use Python 3.11+, Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). The comparison runs locally without a model account or Docker.

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync --locked --project catalog/asteria_factory
uv run --locked --project catalog/asteria_factory optpilot experiment run \
  --project catalog/asteria_factory --study compare-normal \
  --store ./asteria-case-records --run-id asteria-normal-case
```

The [case study](https://github.com/MINDS-THU/OptPilot/blob/main/docs/case-study-asteria.md) explains how to inspect the run and export a report. The [trial data](https://github.com/MINDS-THU/OptPilot/blob/main/docs/case-studies/asteria.json) includes the seeds, individual measurements and frozen candidate versions. For an independent run, use a new store directory and run ID.

## Simulation scenes

Preview the three built-in scenes planned for Desktop 0.3.0.

| Wafer Fab | Automated Chemistry Lab | Three-floor Machining & Assembly Plant |
| :---: | :---: | :---: |
| [![Lithography tools in the wafer fab](https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/media/scenes/wafer-fab.webp)](https://github.com/MINDS-THU/OptPilot/blob/main/website/static/media/scenes/wafer-fab.webp) | [![Robots and instruments in the automated lab](https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/media/scenes/automated-lab.webp)](https://github.com/MINDS-THU/OptPilot/blob/main/website/static/media/scenes/automated-lab.webp) | [![Cutaway of the three-floor machining and assembly plant](https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/media/scenes/asteria-factory.webp)](https://github.com/MINDS-THU/OptPilot/blob/main/website/static/media/scenes/asteria-factory.webp) |

[Explore the simulation scenes](https://github.com/MINDS-THU/OptPilot/blob/main/website/content/docs/scenes/index.mdx) · [Follow a recorded Desktop evaluation](https://minds-thu.github.io/OptPilot/#measurement-title)

## Choose Core or Desktop

| | Core | Desktop |
| --- | --- | --- |
| Use it for | Scripts, custom graders, repeatable experiments and integrations | A local workspace for project files, assistant conversations and result inspection |
| Get it | [PyPI](https://pypi.org/project/optpilot/) or this checkout | [Release installers](https://github.com/MINDS-THU/OptPilot/releases/latest) |
| Platforms | Python 3.10+; some runners have additional requirements | macOS Apple Silicon, Windows x64, Linux x64 |
| Source and license | Public source under [Apache-2.0](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE) | Private source repository. See binary license below. |

This repository documents the Core 0.3.0 development checkout. [Install Core or find Desktop installers](https://github.com/MINDS-THU/OptPilot/blob/main/docs/installation.md). The headless factory study uses a project manifest. See [versioned definitions](https://github.com/MINDS-THU/OptPilot/blob/main/docs/definition-contracts.md) and [local evaluation](https://github.com/MINDS-THU/OptPilot/blob/main/docs/local-evaluation.md) for the Core APIs used by Desktop.

The Desktop 0.3.0 client binaries distributed with `LICENSE-DESKTOP.txt` use [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0) for OptPilot’s own code. Third-party components and reference materials retain their own terms.

## What you can inspect

- **Comparison inputs:** exact saved candidate, case, grader and environment versions, selected metrics and repetitions.
- **Individual outcomes:** trial inputs, metric values, failures and evidence. A measured zero stays distinct from a missing score.
- **The next iteration:** rerun changed candidates, resume interrupted runs or let a generator propose candidates within a budget.
- **Execution records:** run trusted Python graders locally or on SSH workers, use Harbor for Docker-backed evaluations, record operator measurements or import external results with explicit version bindings.

OptPilot preserves the evidence you provide. Representative cases, useful metrics and appropriate isolation remain part of experiment design. [Experiment model](https://github.com/MINDS-THU/OptPilot/blob/main/docs/concepts.md) · [Choosing a runner](https://github.com/MINDS-THU/OptPilot/blob/main/docs/capabilities.md)

## Explore and contribute

- [Factory model source](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/asteria_factory/): inspect the dispatch policies, simulator and grader.
- [Shared instrument](https://github.com/MINDS-THU/OptPilot/blob/main/docs/resource-tutorial.md): coordinate trials using a simulated colorimeter.
- [Diagnostics and reports](https://github.com/MINDS-THU/OptPilot/blob/main/docs/diagnostics-and-reports.md): check local setup and export a recorded comparison from the development checkout.
- [Optional Optuna integration](https://github.com/MINDS-THU/OptPilot/blob/main/docs/optuna.md): tune a synthetic inventory policy and evaluate the selected frozen candidate on separate holdout cases.
- [Contributing](https://github.com/MINDS-THU/OptPilot/blob/main/CONTRIBUTING.md): development setup, focused changes and validation.
- [Scoped first contributions](https://github.com/MINDS-THU/OptPilot/blob/main/docs/contributor-starter-tasks.md): reproducible tasks with acceptance criteria.
- [Support](https://github.com/MINDS-THU/OptPilot/blob/main/SUPPORT.md), [security reporting](https://github.com/MINDS-THU/OptPilot/blob/main/SECURITY.md), [community conduct](https://github.com/MINDS-THU/OptPilot/blob/main/CODE_OF_CONDUCT.md) and [release notes](https://github.com/MINDS-THU/OptPilot/blob/main/CHANGELOG.md).

Bug reports, clearer examples, translations and reproductions of real evaluation workflows are useful contributions. See the [roadmap](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md) for current priorities; proposed work is not a release promise.
