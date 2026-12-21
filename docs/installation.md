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

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and use Python 3.10 or newer. Extract the [Core 0.3.0 source ZIP](https://github.com/MINDS-THU/OptPilot/archive/3bb58855b9af899599775ab1b075bda39dcf607e.zip) or use a matching checkout. Open a terminal in the extracted directory containing `pyproject.toml` and `catalog/`.

```sh
uv sync
uv run optpilot --version
uv run optpilot --help
```

From the checkout, run the [reporting-agent comparison](agent-tool-workflow.md). It runs locally on synthetic data and needs no model account or Docker. The [production dispatch study](case-study-asteria.md) adds a simulator with its own locked dependencies.

## Desktop installers

The [English](https://minds-thu.github.io/OptPilot/docs/demo/) and [简体中文](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo/) guides show the available Desktop version for macOS on Apple silicon, Windows x64 and Linux x64. Verify the standalone files against the checksum list for that version. The Windows EXE is unsigned. Check the download page for Microsoft Store availability.

The [example packages](https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0) shown in the walkthroughs require Desktop 0.3.0. Desktop 0.2.0 cannot import them. You can [run the Wafer Fab comparison in Python](https://minds-thu.github.io/OptPilot/docs/start/#install-core) with the source ZIP and the Wafer Fab package without installing Desktop.

Core is open source under [Apache 2.0](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE). Desktop is closed source.

OptPilot Desktop 0.3.0 will be free to use under a proprietary license, including for research, teaching and commercial work. See `LICENSE-DESKTOP.txt` in the installer for the full terms. Earlier Desktop releases keep their original licenses. Third-party components and reference materials retain their own terms.

## Requirements for other workflows

| Workflow | What to prepare |
| --- | --- |
| Simulated display calibration | A macOS or Linux shell and the Core checkout. The bundled driver uses a POSIX file lock and starts the simulated instrument locally. [Resource tutorial](resource-tutorial.md) |
| Harbor agent evaluation | A working Harbor executable, Docker and credentials required by your chosen agent/model. Hosted calls may incur provider charges. [Execution options](capabilities.md) |
| Native grading on another machine | A reachable POSIX SSH host, a verified host key, non-interactive login, and Python with the grader's dependencies on that host. [Operations](operations.md) |
| Project-specific dependencies | Check the project's setup instructions for simulator libraries, solvers or model credentials its grader or generator requires. |

Native graders execute project code with the permissions of their runtime. Use trusted projects and appropriate isolation. For setup failures or version mismatches, see [troubleshooting](troubleshooting.md).
