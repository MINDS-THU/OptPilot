# <img src="https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/img/optpilot-mark.png" alt="" width="36" height="36" align="absmiddle"> OptPilot

**Optimize decisions in complex systems.**

[![Core CI](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml/badge.svg)](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/optpilot)](https://pypi.org/project/optpilot/)
[![Core license: Apache-2.0](https://img.shields.io/badge/Core_license-Apache--2.0-blue.svg)](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE)

English · [简体中文](https://github.com/MINDS-THU/OptPilot/blob/main/README.zh-CN.md)

[Website](https://minds-thu.github.io/OptPilot/) · [Documentation](https://minds-thu.github.io/OptPilot/reference/) · [Desktop downloads](https://minds-thu.github.io/OptPilot/docs/demo/) · [Roadmap](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md)

OptPilot helps teams and agents define and evaluate decisions across system design, operations and execution. Specify what a proposed solution can change, what the system exposes and how to measure the result. Saved evaluations link results to the exact versions that produced them.

The same definitions can describe a tool workflow, a network scheduling problem or a simulated physical system. Each project supplies the environment and evaluation conditions.

## Run the agent tool workflow

The example compares workflow structure, request admission and retry behavior. It executes read-only SQLite tools on synthetic usage data with a fixed request workload. It needs no model account or remote service. Use a new output directory each time.

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv run python catalog/agent_tool_workflow/run.py ./reporting-workflow-results
```

Open `report.html` for the comparison or follow the [technical guide](https://minds-thu.github.io/OptPilot/reference/agent-tool-workflow/) to inspect the request records and versioned inputs.

## Simulation scenes

The [example projects](https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0) are available in English and Simplified Chinese. Opening them in Desktop requires the 0.3.0 client used in the walkthroughs. The older Desktop 0.2.0 installer includes an earlier Asteria project and cannot import these packages.

| Wafer Fab | Automated Chemistry Lab | Three-floor Machining & Assembly Plant |
| :---: | :---: | :---: |
| [![Lithography tools in the wafer fab](https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/media/scenes/wafer-fab.webp)](https://github.com/MINDS-THU/OptPilot/blob/main/website/static/media/scenes/wafer-fab.webp) | [![Robots and instruments in the automated lab](https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/media/scenes/automated-lab.webp)](https://github.com/MINDS-THU/OptPilot/blob/main/website/static/media/scenes/automated-lab.webp) | [![Cutaway of the three-floor machining and assembly plant](https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/media/scenes/asteria-factory.webp)](https://github.com/MINDS-THU/OptPilot/blob/main/website/static/media/scenes/asteria-factory.webp) |

[Explore the example projects](https://minds-thu.github.io/OptPilot/docs/scenes/)

## Choose Core or Desktop

| | Core | Desktop |
| --- | --- | --- |
| Use it for | Scripts, custom graders, repeatable experiments and integrations | A local workspace for project files, assistant conversations and result inspection |
| Get it | [PyPI](https://pypi.org/project/optpilot/) or this checkout | [Release installers](https://minds-thu.github.io/OptPilot/docs/demo/) |
| Platforms | Python 3.10+. Some runners have additional requirements | macOS Apple Silicon, Windows x64, Linux x64 |
| Source and license | Public source under [Apache-2.0](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE) | Private source repository. See binary license below. |

The reference covers Core 0.3.0. [Install Core or find Desktop installers](https://github.com/MINDS-THU/OptPilot/blob/main/docs/installation.md). See [versioned definitions](https://github.com/MINDS-THU/OptPilot/blob/main/docs/definition-contracts.md) and [local evaluation](https://github.com/MINDS-THU/OptPilot/blob/main/docs/local-evaluation.md) for the Core APIs used by Desktop.

OptPilot Desktop 0.3.0 will be free to use under a proprietary license, including for research, teaching and commercial work. See `LICENSE-DESKTOP.txt` in the installer for the full terms. Earlier Desktop releases keep their original licenses. Third-party components and reference materials retain their own terms.

## Reference and contributions

- [Definition contracts](docs/definition-contracts.md) explain how environments, tasks, candidates and evaluations fit together.
- [Runner capabilities](docs/capabilities.md) cover where and how each evaluation workflow runs.
- [Results and evidence](docs/evidence.md) show how to trace a saved score back to its measurement.
- [Contributing](CONTRIBUTING.md) covers development and validation. See also [support](SUPPORT.md), [security reporting](SECURITY.md), and the [changelog](CHANGELOG.md).
