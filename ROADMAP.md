# OptPilot roadmap

This roadmap describes priorities for the public Core and the separately distributed Desktop client. It is not a commitment to delivery dates. Propose a concrete workflow or help with an item through [GitHub Issues](https://github.com/MINDS-THU/OptPilot/issues).

## Current development: make the first comparison easy to inspect

- Package a small offline document-search starter with Core and expose `init` and `demo`.
- Provide readable run summaries and a portable comparison report.
- Make setup problems diagnosable without exposing credentials.
- Provide English and Chinese entry-point documentation and Desktop language selection.
- Establish contribution, support, security and release documentation.
- Upgrade active experiment and resource stores transactionally, retaining verified pre-upgrade backups and rejecting incompatible newer layouts.
- Export complete frozen experiments into explicitly reviewed bundles; restore into new stores and replay the offline starter.
- Capture observed Python runtime receipts, expose descriptive matched-case comparisons and retain missing/partial evidence explicitly.
- Load bounded run/version/trial pages and fetch selected evidence separately; keep full exports available.
- Extract read projections and shared content identities, enforce active import boundaries and document public API compatibility.
- Keep quality gates incremental, pin external Actions and bind release attestations to source/artifact identities.
- Provide an optional Optuna adapter with a reproducible synthetic inventory training/holdout example.

See the [0.3.0 changelog](CHANGELOG.md#030) for the features shipped in Core and Desktop.

## Next: make releases and contributions dependable

- Maintain GitHub private vulnerability reporting (enabled) and the approved private conduct-reporting route.
- Maintain the separate Desktop binary notices and keep Desktop source private.
- Maintain macOS signing and notarization, platform smoke tests and checksums. Work toward Windows distribution through Microsoft Store.
- Keep and extend the installed-wheel first-run checks now added to CI; verify future starter and documentation changes against packaged resources.
- Keep both website locales, command help and release notes consistent with shipped behavior.
- Define a small contributor path with reproducible issues, owned review areas and examples that run without paid services.

A release is ready when a new user can install it, run the documented comparison, explain one result and report a problem using public instructions.

## Then: simplify the implementation without losing evidence

- Separate manifest validation, version selection, execution and result presentation behind clear public contracts.
- Add regression coverage around interruption, retries, missing scores, imported results and resource accounting before changing these paths.
- Reduce duplicated schemas and oversized modules incrementally; preserve supported project formats and retained run history.
- Document compatibility and migration decisions alongside the affected interfaces.

## Expand through reproducible examples

- Add small examples from real optimization workflows, with baselines, declared dependencies and an explanation of what the metric does and does not measure.
- Improve comparison and evidence export so another person can inspect a result without reconstructing the original workspace.
- Add integrations when there is a concrete runner or workflow and a way to test it.
- Extend localization when contributors can maintain the translation and its first-run path.

We will judge progress by successful first runs, reproducible reports and sustained contributions.
