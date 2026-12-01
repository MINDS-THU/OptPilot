# Changelog

This file summarizes user-visible changes. Published artifacts and their checksums are listed in [GitHub Releases](https://github.com/MINDS-THU/OptPilot/releases).

## Unreleased

Changes in the development checkout; not yet available in the 0.2.0 PyPI package or Desktop installers:

- A bundled offline document-search starter and `optpilot init` / `optpilot demo` commands.
- `optpilot doctor` for local setup diagnostics, including JSON output.
- Explicit, bounded Docker/SSH service probes in `doctor`; default checks remain local and exported diagnostics omit raw connection output.
- `optpilot experiment report` for portable HTML or JSON comparison summaries, with optional evidence. Reports are not runnable project backups.
- Explicitly opted-in portable experiment bundles with frozen inputs, checksummed evidence, validation before restore and offline replay into a new store.
- Observed native/SSH Python runtime receipts and descriptive matched-case comparisons in reports. Imported or older results keep unknown runtime provenance explicit.
- Bounded run history, graph, version, trial and generation queries; exact summary counts and selected-trial evidence loading for large histories.
- Bounded worker output and descendant cleanup, including Windows Job Object containment for managed Core Python workers.
- Active read-query modules and shared content identities separated from run control and the retained Realm implementation, with compatibility and architecture checks.
- Locked quality tooling, commit-pinned GitHub Actions and source/artifact provenance checks in release workflows.
- An optional Optuna parameter generator and a synthetic inventory example with separate training and holdout evaluations.
- Versioned, transactional migrations for active experiment, resource and SSH-target databases. Compatible existing stores receive a verified backup before upgrade; newer or incompatible schemas are rejected. See [architecture and recovery](docs/architecture.md).
- English and Chinese READMEs, first-run and Desktop installation guides.
- Public contribution, support, security, conduct and roadmap documentation.

Desktop English/Chinese language selection is developed in the separate private Desktop repository and will ship in a future Desktop release.

## 0.2.0 — 2026-11-29

- Core 0.2.0 published on PyPI.
- Desktop installers published for macOS Apple Silicon, Windows x64 and Linux x64.
- Desktop includes a managed Python runtime and dependencies for the bundled Asteria example.
- Release assets include SHA-256 checksums. The macOS installer is ad hoc signed with notarization pending; the Windows installer is unsigned.

See the [0.2.0 release](https://github.com/MINDS-THU/OptPilot/releases/tag/v0.2.0) for the original release notes and assets. Core and Desktop are distributed separately and have different source/license boundaries.
