# Install OptPilot

Use Core for scripts, custom graders and repeatable experiments. Use [Desktop](https://minds-thu.github.io/OptPilot/docs/demo) to work with project files, assistant conversations and results in one window. Desktop has its own installer and managed Python runtime.

## Core from PyPI

Use Python 3.10 or newer and a virtual environment to install Core from [PyPI](https://pypi.org/project/optpilot/).

```sh
python -m pip install optpilot
optpilot --version
optpilot --help
```

This reference covers Core 0.3.0. Check the version printed by the CLI. If PyPI does not yet list 0.3.0, [use the source checkout](#core-from-source).

## Core from source

Install Git, Python 3.10 or newer and [uv](https://docs.astral.sh/uv/getting-started/installation/). Clone the repository and run the CLI with the checkout’s dependencies.

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run optpilot --version
uv run optpilot --help
```

From the checkout, try the [factory dispatch comparison](case-study-asteria.md). It uses Python 3.11 or newer and a locked dependency set. Downloading dependencies needs internet access; the simulation itself runs locally and requires no model account or Docker.

## Desktop installers

[Download Desktop](https://github.com/MINDS-THU/OptPilot/releases/latest) and follow the platform instructions in the [English](https://minds-thu.github.io/OptPilot/docs/demo) or [简体中文](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo) guide. The guides cover macOS Apple Silicon, Windows x64 and Linux x64, including signature status and checksums. You do not need to install the Core CLI to open the built-in examples.

Core source is public under [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0). Desktop source is private. The Desktop 0.3.0 binaries distributed with `LICENSE-DESKTOP.txt` use Apache 2.0 for OptPilot’s own code; third-party components and example material retain their own terms.

## Requirements for other workflows

| Workflow | What to prepare |
| --- | --- |
| Simulated display calibration | A macOS or Linux shell and the Core checkout. The bundled driver uses a POSIX file lock and starts the simulated instrument locally. [Resource tutorial](resource-tutorial.md) |
| Harbor agent evaluation | A working Harbor executable, Docker and credentials required by your chosen agent/model. Hosted calls may incur provider charges. [Execution options](capabilities.md) |
| Native grading on another machine | A reachable POSIX SSH host, a verified host key, non-interactive login, and Python with the grader's dependencies on that host. [Operations](operations.md) |
| Project-specific dependencies | Check the project's setup instructions for simulator libraries, solvers or model credentials its grader or generator requires. |

Native graders execute project code with the permissions of their runtime. Use trusted projects and appropriate isolation. For setup failures or version mismatches, see [troubleshooting](troubleshooting.md).
