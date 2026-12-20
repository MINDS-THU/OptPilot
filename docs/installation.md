# Install OptPilot

Use Core for scripts, custom graders and repeatable experiments. Use [Desktop](https://minds-thu.github.io/OptPilot/docs/demo) to work with project files, assistant conversations and results in one window. Desktop has its own installer and managed Python runtime.

## Core from PyPI

This reference covers **Core 0.3.0**. Check [PyPI release history](https://pypi.org/project/optpilot/#history) for that version. If available, install it in a virtual environment with Python 3.10 or newer.

```sh
python -m pip install "optpilot==0.3.0"
optpilot --version
optpilot --help
```

Check that the CLI prints `0.3.0`. For the scripts in `catalog/`, or if PyPI does not yet list that version, [check for the matching source](#core-from-source). The wheel contains the Core library and CLI.

## Core from source

Use [uv](https://docs.astral.sh/uv/getting-started/installation/) with Python 3.10 or newer. If you have a 0.3.0 checkout, start at `uv sync` in its root. Otherwise, check [GitHub Releases](https://github.com/MINDS-THU/OptPilot/releases) for the `v0.3.0` tag before cloning it with Git. If the tag is unavailable, you can still [inspect the saved wafer fab results](https://minds-thu.github.io/OptPilot/docs/start/#compare-results).

```sh
git clone --branch v0.3.0 --depth 1 https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run optpilot --version
uv run optpilot --help
```

From the checkout, run the [reporting-agent comparison](agent-tool-workflow.md). It runs locally on synthetic data and needs no model account or Docker. The [production dispatch study](case-study-asteria.md) adds a simulator with its own locked dependencies.

## Desktop installers

Look for the `v0.3.0` installers in [GitHub Releases](https://github.com/MINDS-THU/OptPilot/releases). Follow the [English](https://minds-thu.github.io/OptPilot/docs/demo) or [简体中文](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo) guide to verify and install the file for macOS on Apple silicon, Windows x64 or Linux x64. Desktop includes Core. Download projects on demand from **Home → Project library** or use **Import package** to open a trusted `.optpilot` file from `examples-v0.3.0`.

Core source is public under [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0). Desktop source is private. The Desktop 0.3.0 binaries distributed with `LICENSE-DESKTOP.txt` use Apache 2.0 for OptPilot’s own code. Third-party components and example material retain their own terms.

## Requirements for other workflows

| Workflow | What to prepare |
| --- | --- |
| Simulated display calibration | A macOS or Linux shell and the Core checkout. The bundled driver uses a POSIX file lock and starts the simulated instrument locally. [Resource tutorial](resource-tutorial.md) |
| Harbor agent evaluation | A working Harbor executable, Docker and credentials required by your chosen agent/model. Hosted calls may incur provider charges. [Execution options](capabilities.md) |
| Native grading on another machine | A reachable POSIX SSH host, a verified host key, non-interactive login, and Python with the grader's dependencies on that host. [Operations](operations.md) |
| Project-specific dependencies | Check the project's setup instructions for simulator libraries, solvers or model credentials its grader or generator requires. |

Native graders execute project code with the permissions of their runtime. Use trusted projects and appropriate isolation. For setup failures or version mismatches, see [troubleshooting](troubleshooting.md).
