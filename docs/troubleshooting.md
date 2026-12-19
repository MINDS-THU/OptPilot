# Troubleshooting

Start by recording the exact command or Desktop action, OptPilot version, OS/architecture and whether the project runs locally or on a remote worker. Avoid changing several settings at once.

## The CLI cannot find `init`

Follow [Core checkout setup](installation.md#core-development-checkout) and run `uv run optpilot --help` from the repository root. If you installed from PyPI, check the installed version and consult its command help.

Check `optpilot --version` and `uv run optpilot --version` separately if they appear to run different code.

## The project directory is not empty

`init` creates a definition-v1 project in a new or empty directory. Choose a new directory to start from scratch. To reopen a project, use its existing project and ledger paths.

## Python or dependencies are missing

Core requires Python 3.10 or newer. Install the project's dependencies into the same environment as the CLI. Some examples require a newer Python version; the [factory dispatch comparison](case-study-asteria.md) requires Python 3.11 or newer.

Desktop includes a managed Python runtime for the built-in examples. If you select a different interpreter for your project in Desktop settings, check the Python version and dependencies in that environment. [Desktop first launch](https://minds-thu.github.io/OptPilot/docs/demo)

## An installer is blocked or does not open

Use the [download guide](https://minds-thu.github.io/OptPilot/docs/demo) to check your operating system and CPU architecture. Check the installer checksum and signing status for the release you downloaded, then follow the guide for your platform.

## The CLI cannot find a review or run

A review or run belongs to a particular ledger. Use the same project and `--store` location for review, run and detail commands. The default ledger is `.optpilot/experiments` inside the project. Copy the complete review/run ID from the output.

Do not delete the ledger to fix a lookup error. First check the working directory, project path and store arguments. [Run operations](operations.md)

## A run stopped or some trials failed

Inspect `experiment detail` and individual attempts before retrying. Keep the original review and run identity when resuming interrupted work; the [operations guide](operations.md) covers resume behavior and runner diagnostics.

For an SSH worker, confirm the verified host key, non-interactive access and remote Python dependencies. For Harbor, confirm that its executable, Docker and required provider credentials are available in the environment executing the job.

## The mean score looks better but some trials are missing

Read `validTrials` and `totalTrials` together. A successful trial with score zero is a measurement; a failed attempt with no score is not. An average over fewer valid cases does not by itself establish an improvement. Inspect failed cases and compare candidates under the same reviewed conditions. [Results and evidence](evidence.md)

## Still stuck

Create a minimal reproduction and use [GitHub Issues](https://github.com/MINDS-THU/OptPilot/issues). English and Chinese reports are welcome. Include versions, expected/actual behavior and relevant redacted logs. Do not attach an entire ledger, Desktop settings, credentials or private datasets. See [support](https://github.com/MINDS-THU/OptPilot/blob/main/SUPPORT.md) and [security reporting](https://github.com/MINDS-THU/OptPilot/blob/main/SECURITY.md).
