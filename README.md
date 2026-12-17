# OptPilot

**Compare candidate solutions under the same conditions, then trace each score to the trial that produced it.**

[![Core CI](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml/badge.svg)](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/optpilot)](https://pypi.org/project/optpilot/)
[![Core license: Apache-2.0](https://img.shields.io/badge/Core_license-Apache--2.0-blue.svg)](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE)

English · [简体中文](https://github.com/MINDS-THU/OptPilot/blob/main/README.zh-CN.md)

[Website](https://minds-thu.github.io/OptPilot/) · [Documentation](https://minds-thu.github.io/OptPilot/reference/) · [Desktop downloads](https://github.com/MINDS-THU/OptPilot/releases/latest) · [Roadmap](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md)

OptPilot Core is a Python library and CLI for iterative optimization. Choose candidates, evaluation cases and metrics. OptPilot freezes their versions before execution and records the measurements, failures and evidence. Compare programs, policies or parameter settings, including candidates proposed by an AI assistant.

## Simulation scenes

Preview the three built-in scenes planned for Desktop 0.3.0.

| Wafer Fab | Automated Chemistry Lab | Three-floor Machining & Assembly Plant |
| :---: | :---: | :---: |
| [![Lithography tools in the wafer fab](website/static/media/scenes/wafer-fab.webp)](website/static/media/scenes/wafer-fab.webp) | [![Robots and instruments in the automated lab](website/static/media/scenes/automated-lab.webp)](website/static/media/scenes/automated-lab.webp) | [![Multilevel Asteria factory cutaway](website/static/media/scenes/asteria-factory.webp)](website/static/media/scenes/asteria-factory.webp) |

[Explore the simulation scenes](website/content/docs/scenes/index.mdx) · [Watch the Desktop demo](https://minds-thu.github.io/OptPilot/#walkthrough-title)

## Run your first experiment

The development checkout includes an offline document-search example: two rankers, six articles and five labeled questions. It needs Python 3.10+, Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). No model account, API key or Docker is needed; dependency installation requires internet access.

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run optpilot demo ./my-first-experiment
```

`init` and `demo` are available in the development checkout. If you installed Core **0.2.0** from PyPI, use the installed CLI and matching example files to run the same comparison. [First experiment with Core 0.2.0](https://minds-thu.github.io/OptPilot/docs/start#core-020)

The demo creates an editable project, reviews its inputs and runs 10 trials. Its summary reports:

| Candidate | Scored trials | Mean reciprocal rank |
| --- | ---: | ---: |
| Word count | 5 / 5 | 0.7667 |
| BM25 | 5 / 5 | 1.0000 |

Change a ranker in the project, then rerun the command to retain a new comparison. Reviewed versions and trial evidence stay in `my-first-experiment/.optpilot/experiments`. These five questions demonstrate the workflow; they do not establish general search quality. [Understand the result](https://github.com/MINDS-THU/OptPilot/blob/main/docs/getting-started.md)

## Choose Core or Desktop

| | Core | Desktop |
| --- | --- | --- |
| Use it for | Scripts, custom graders, repeatable experiments and integrations | A local workspace for project files, assistant conversations and result inspection |
| Get it | [PyPI](https://pypi.org/project/optpilot/) or this checkout | [Release installers](https://github.com/MINDS-THU/OptPilot/releases/latest) |
| Platforms | Python 3.10+; some runners have additional requirements | macOS Apple Silicon, Windows x64, Linux x64 |
| Source and license | Public source under [Apache-2.0](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE) | Private source repository. See binary license below. |

Install the released Core CLI in a Python virtual environment with `python -m pip install "optpilot==0.2.0"`. See [installation](https://github.com/MINDS-THU/OptPilot/blob/main/docs/installation.md) for checkout and runner requirements.

Desktop 0.2.0 includes a managed Python runtime. The [download guide](https://minds-thu.github.io/OptPilot/docs/demo) explains signing status and checksums. English/Chinese switching is in development and is not in the 0.2.0 installer.

For the upcoming Desktop 0.3.0 series, [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0) covers OptPilot’s own client binaries distributed with `LICENSE-DESKTOP.txt`. You can use them commercially at no charge, modify them and redistribute them under the license terms. Third-party components and bundled reference materials retain their own terms. Earlier releases keep their original terms.

## What you can inspect

- **Comparison inputs:** exact saved candidate, case, grader and environment versions, selected metrics and repetitions.
- **Individual outcomes:** trial inputs, metric values, failures and evidence. A measured zero stays distinct from a missing score.
- **The next iteration:** rerun changed candidates, resume interrupted runs or let a generator propose candidates within a budget.
- **Execution records:** run trusted Python graders locally or on SSH workers, use Harbor for Docker-backed evaluations, record operator measurements or import external results with explicit version bindings.

OptPilot preserves the evidence you provide. Representative cases, useful metrics and appropriate isolation remain part of experiment design. [Experiment model](https://github.com/MINDS-THU/OptPilot/blob/main/docs/concepts.md) · [Choosing a runner](https://github.com/MINDS-THU/OptPilot/blob/main/docs/capabilities.md)

## Explore and contribute

- [Document search](https://github.com/MINDS-THU/OptPilot/blob/main/docs/getting-started.md): explain a score through one ranked result.
- [Factory dispatch](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/asteria_factory/): compare three rules on matched random seeds in a simulated facility.
- [Shared instrument](https://github.com/MINDS-THU/OptPilot/blob/main/docs/resource-tutorial.md): coordinate trials using a simulated colorimeter.
- [Diagnostics and reports](https://github.com/MINDS-THU/OptPilot/blob/main/docs/diagnostics-and-reports.md): check local setup and export a recorded comparison from the development checkout.
- [Measured case studies](https://github.com/MINDS-THU/OptPilot/blob/main/docs/case-study-document-search.md): inspect saved retrieval results and a [factory-policy comparison](https://github.com/MINDS-THU/OptPilot/blob/main/docs/case-study-asteria.md), with exact versions, coverage and limitations.
- [Optional Optuna integration](https://github.com/MINDS-THU/OptPilot/blob/main/docs/optuna.md): tune a synthetic inventory policy and evaluate the selected frozen candidate on separate holdout cases.
- [Contributing](https://github.com/MINDS-THU/OptPilot/blob/main/CONTRIBUTING.md): development setup, focused changes and validation.
- [Scoped first contributions](https://github.com/MINDS-THU/OptPilot/blob/main/docs/contributor-starter-tasks.md): reproducible tasks with acceptance criteria.
- [Support](https://github.com/MINDS-THU/OptPilot/blob/main/SUPPORT.md), [security reporting](https://github.com/MINDS-THU/OptPilot/blob/main/SECURITY.md), [community conduct](https://github.com/MINDS-THU/OptPilot/blob/main/CODE_OF_CONDUCT.md) and [release notes](https://github.com/MINDS-THU/OptPilot/blob/main/CHANGELOG.md).

Bug reports, clearer examples, translations and reproductions of real evaluation workflows are useful contributions. See the [roadmap](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md) for current priorities; proposed work is not a release promise.
