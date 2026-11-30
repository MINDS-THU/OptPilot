# Contributing to OptPilot

Contributions to the public Core, CLI, examples and documentation are welcome. You can report problems and propose changes in English or Chinese. Please follow the [community conduct guidelines](CODE_OF_CONDUCT.md).

The Electron Desktop source is maintained in a separate private repository. Desktop bug reports can be filed here with the component identified, but this repository cannot accept changes to that source.

## Start with a concrete problem

- Search [existing issues](https://github.com/MINDS-THU/OptPilot/issues) before opening a new one.
- For a bug, include a minimal project, the command or actions taken, expected and actual results, versions, and redacted logs.
- For a feature, describe the evaluation workflow it enables and a small example. Discuss broad API or architecture changes before investing in an implementation.
- Useful first contributions include clearer error messages, documentation corrections, translations and small reproducible examples. See [the roadmap](ROADMAP.md) for priorities.

Never post credentials or private datasets in issues, PRs or fixtures. Follow [SECURITY.md](SECURITY.md) for potential vulnerabilities.

## Develop and validate

Use Python 3.10+ and [uv](https://docs.astral.sh/uv/getting-started/installation/):

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run python -m unittest discover -s tests/core -p 'test_*.py'
./scripts/smoke_test.sh
uv run --group docs mkdocs build --strict
```

Start with checks relevant to your change, then run the applicable broader checks before submitting. The [development guide](docs/development.md) maps features to code, describes website checks and explains distribution validation. Repository-specific instructions are in [AGENTS.md](AGENTS.md).

## Submit a pull request

1. Create a branch in your fork with one coherent change.
2. Preserve the public experiment contracts and retained evidence. Document intentional behavior or schema changes.
3. Add a regression test for a behavior fix; run tutorial commands for documentation changes. Keep fixtures small and independent of private services.
4. Explain the problem, the resulting behavior, checks actually run and any checks you could not run. Link a related issue when one exists.
5. Update English and Chinese entry-point content together when changing installation, first-run instructions or release availability.

Keep generated build output, credentials, local experiment stores and unrelated formatting out of the PR. Contributions to this repository are distributed under its [Apache-2.0 license](LICENSE); include attribution and compatible licensing for third-party material. This does not change the separate Desktop source boundary.
