# Install OptPilot

These guides use OptPilot Core 0.2.0. Clone the repository to follow tutorials that use files from the checkout.

## Install Core

You need Git, Python 3.10 or newer, and uv. The checkout includes the project files used in the tutorials. [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run optpilot --help
```

The help lists `experiment`, `validate` and `schema`. Run `uv run optpilot --version` to check the installed Core version. In a Python virtual environment managed with pip, `python -m pip install .` from the checkout installs the same CLI as `optpilot`.

You can now [compare two local document rankers](getting-started.md). The rankers and grading inputs are included in the checkout and run without a model account.

Install the 0.2 series CLI in an existing virtual environment with `python -m pip install "optpilot>=0.2,<0.3"`. [PyPI package](https://pypi.org/project/optpilot/)

## Requirements for other workflows

| Workflow | What to prepare |
| --- | --- |
| Simulated display calibration | A macOS or Linux shell and the Core checkout. The bundled driver uses a POSIX file lock and starts the simulated instrument locally. [Resource tutorial](resource-tutorial.md) |
| Harbor agent evaluation | A working Harbor executable, Docker, and the credentials required by your chosen agent and model. Hosted model calls can incur provider charges. [Execution options](capabilities.md) |
| Native grading on another machine | A reachable POSIX SSH host, a verified host key, non-interactive login, and Python with the grader's dependencies on that host. [Operations](operations.md) |
| Project-specific dependencies | Check the project setup instructions for any simulator libraries, solvers or model credentials its grader or generator requires. |
