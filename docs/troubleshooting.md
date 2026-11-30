# Troubleshooting

Start by recording the exact command or Desktop action, OptPilot version, OS/architecture and whether the project runs locally or on a remote worker. Avoid changing several settings at once.

## The CLI cannot find `demo` or `init`

These commands are in the development checkout and are not in published Core 0.2.0. Follow [checkout installation](installation.md#development-checkout-new-first-run-commands) and run `uv run optpilot --help` from that checkout. Alternatively, use the [0.2.0 manual workflow](getting-started.md#manual-workflow-for-core-020).

Check `optpilot --version` and `uv run optpilot --version` separately if they appear to run different code.

## The starter directory is not empty

`init` creates a new or empty directory and refuses to overwrite an existing project. Pick another directory. To rerun an existing starter with its history, use `demo` on that project. Review your modifications before running it: it executes the project's authored comparison.

## Python or dependencies are missing

Core requires Python 3.10+. Use the Python environment that owns the CLI, and install the dependencies declared by the project you are running. The offline document-search starter does not need model credentials, Docker or a simulator.

Desktop 0.2.0 includes managed Python. If you select your own interpreter in Desktop settings, check that interpreter's version and the project's dependencies. The bundled Asteria viewer uses the managed runtime independently of this selection. [Desktop first launch](https://minds-thu.github.io/OptPilot/docs/demo)

## An installer is blocked or does not open

Check the platform and CPU architecture against the [download guide](https://minds-thu.github.io/OptPilot/docs/demo), verify its SHA-256 checksum and read that release's signing status. macOS 0.2.0 is ad hoc signed with notarization pending; Windows 0.2.0 is unsigned. Follow platform guidance for a package you have verified and chosen to trust; do not disable system protection globally.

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
