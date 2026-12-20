# Install OptPilot

Use Core for scripts, custom graders and repeatable experiments. Use [Desktop](https://minds-thu.github.io/OptPilot/docs/demo) to work with project files, assistant conversations and results in one window. Desktop has its own installer and managed Python runtime.

## Core from PyPI

Install [OptPilot Core 0.3.0 from PyPI](https://pypi.org/project/optpilot/0.3.0/) in a virtual environment with Python 3.10 or newer.

```sh
python -m pip install "optpilot==0.3.0"
optpilot --version
optpilot --help
```

Check that the CLI prints `0.3.0`. The wheel contains the Core library and CLI. To run the example scripts in `catalog/`, [download the matching source](#core-from-source).

## Core from source

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and use Python 3.10 or newer. Extract the [Core 0.3.0 source ZIP](https://github.com/MINDS-THU/OptPilot/archive/refs/tags/v0.3.0.zip) or use a matching checkout. Open a terminal in the extracted directory containing `pyproject.toml` and `catalog/`.

```sh
uv sync
uv run optpilot --version
uv run optpilot --help
```

From the checkout, run the [reporting-agent comparison](agent-tool-workflow.md). It runs locally on synthetic data and needs no model account or Docker. The [production dispatch study](case-study-asteria.md) adds a simulator with its own locked dependencies.

## Desktop installers

Download Desktop 0.3.0 from the [English](https://minds-thu.github.io/OptPilot/docs/demo/) or [简体中文](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo/) page. Before installing, [verify your download](https://minds-thu.github.io/OptPilot/docs/demo/#verify) against the entry for that filename in [SHA256SUMS.txt](https://github.com/MINDS-THU/OptPilot/releases/download/v0.3.0/SHA256SUMS.txt).

- **macOS on Apple silicon** · The app in the DMG is signed with Developer ID and notarized by Apple.
- **Windows x64** · The standalone EXE is unsigned. Check its source and checksum before opening it. The [download page](https://minds-thu.github.io/OptPilot/docs/demo/) shows Microsoft Store availability.
- **Linux x64** · Use the AppImage on a graphical desktop or the DEB on Debian or Ubuntu.

In Desktop, choose **Home → Project library** to download the [example projects](https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0) used in the walkthroughs. You can [run the Wafer Fab comparison in Python](https://minds-thu.github.io/OptPilot/docs/start/#install-core) with the source ZIP and the Wafer Fab package without installing Desktop.

Core is open source under [Apache 2.0](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE). Desktop is closed source.

Individuals and organizations can install and use Desktop 0.3.0 for free, including for research, teaching and commercial work. Organizations may deploy unmodified copies internally with the license and notices intact. The proprietary license does not grant permission to modify, repackage or redistribute OptPilot’s own Desktop software. Rights under applicable law are unaffected. See the bundled [`LICENSE-DESKTOP.txt`](https://github.com/MINDS-THU/OptPilot/releases/download/v0.3.0/LICENSE-DESKTOP.txt) for the full terms. Third-party components and example materials retain their own terms.

## Requirements for other workflows

| Workflow | What to prepare |
| --- | --- |
| Simulated display calibration | A macOS or Linux shell and the Core checkout. The bundled driver uses a POSIX file lock and starts the simulated instrument locally. [Resource tutorial](resource-tutorial.md) |
| Harbor agent evaluation | A working Harbor executable, Docker and credentials required by your chosen agent/model. Hosted calls may incur provider charges. [Execution options](capabilities.md) |
| Native grading on another machine | A reachable POSIX SSH host, a verified host key, non-interactive login, and Python with the grader's dependencies on that host. [Operations](operations.md) |
| Project-specific dependencies | Check the project's setup instructions for simulator libraries, solvers or model credentials its grader or generator requires. |

Native graders execute project code with the permissions of their runtime. Use trusted projects and appropriate isolation. For setup failures or version mismatches, see [troubleshooting](troubleshooting.md).
