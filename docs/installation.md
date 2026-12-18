# Install OptPilot

Choose the public Python Core for scripts and custom experiments, or [Desktop](https://minds-thu.github.io/OptPilot/docs/demo) for a graphical workspace. Core source is public under Apache 2.0. The Desktop source repository remains private.

## Development checkout: new first-run commands

You need Git, Python 3.10 or newer and [uv](https://docs.astral.sh/uv/getting-started/installation/). Installing dependencies requires internet access; the bundled document-search experiment itself runs offline.

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run optpilot --help
uv run optpilot demo ./my-first-experiment
```

The `init` and `demo` commands are new in the development checkout. They are **not in the published 0.2.0 package**. Run commands with `uv run` from the checkout so they use its environment. An existing installation elsewhere on your PATH may still be 0.2.0.

The demo runs two local rankers on five shared questions and keeps the evidence in the created project. It needs no model account, API key or Docker. [Inspect the first result](getting-started.md)

## Published Core 0.2.0

Create and activate an environment with Python 3.10 or newer.

=== "macOS and Linux"

    ```sh
    python3 -m venv optpilot-020
    source optpilot-020/bin/activate
    ```

=== "Windows (Command Prompt)"

    ```bat
    py -3 -m venv optpilot-020
    optpilot-020\Scripts\activate.bat
    ```

Then install Core and confirm the CLI version prints `0.2.0`.

```sh
python -m pip install "optpilot==0.2.0"
optpilot --version
optpilot --help
```

The released CLI supports `experiment`, `validate` and `schema`. Keep the environment active to run your first comparison with the released CLI and the example files from its matching Git tag. [First experiment with Core 0.2.0](getting-started.md#manual-workflow-for-core-020) · [PyPI package](https://pypi.org/project/optpilot/)

Do not assume a command shown in the development documentation exists in an installed release. Check command help and [release notes](https://github.com/MINDS-THU/OptPilot/blob/main/CHANGELOG.md) when versions differ.

## Desktop installers

[Download the current release](https://github.com/MINDS-THU/OptPilot/releases/latest) for macOS Apple Silicon, Windows x64 or Linux x64. Desktop 0.2.0 includes a managed Python runtime; installing Core separately is not required for the bundled example.

Read the platform instructions and signing status before installing: [English](https://minds-thu.github.io/OptPilot/docs/demo) · [中文](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo). English/Chinese language selection is a development feature and is not included in the 0.2.0 installer.

Desktop 0.3.0 is planned as a formal release **without distribution signing**. The macOS app will use an ad hoc signature without Developer ID or Apple notarization. Neither the Windows app nor the installer will have an Authenticode signature. The operating system may warn you or block installation.

For the upcoming Desktop 0.3.0 series, [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0) covers OptPilot’s own client binaries distributed with `LICENSE-DESKTOP.txt`. You can use them commercially at no charge, modify them and redistribute them under the license terms. Third-party components and bundled reference materials retain their own terms. Earlier releases keep their original terms.

## Requirements for other workflows

| Workflow | What to prepare |
| --- | --- |
| Simulated display calibration | A macOS or Linux shell and the Core checkout. The bundled driver uses a POSIX file lock and starts the simulated instrument locally. [Resource tutorial](resource-tutorial.md) |
| Harbor agent evaluation | A working Harbor executable, Docker and credentials required by your chosen agent/model. Hosted calls may incur provider charges. [Execution options](capabilities.md) |
| Native grading on another machine | A reachable POSIX SSH host, a verified host key, non-interactive login, and Python with the grader's dependencies on that host. [Operations](operations.md) |
| Project-specific dependencies | Check the project's setup instructions for simulator libraries, solvers or model credentials its grader or generator requires. |

Native graders execute project code with the permissions of their runtime. Use trusted projects and appropriate isolation. For setup failures or version mismatches, see [troubleshooting](troubleshooting.md).
