# Changelog

This file summarizes user-visible changes. Published artifacts and their checksums are listed in [GitHub Releases](https://github.com/MINDS-THU/OptPilot/releases).

## 0.3.0

[Install Core 0.3.0 from PyPI](https://pypi.org/project/optpilot/0.3.0/) or [download Desktop 0.3.0 and its SHA-256 checksums](https://github.com/MINDS-THU/OptPilot/releases/tag/v0.3.0).

- Contracts and immutable storage for eight definition types, with separate RuntimeSettings. `optpilot definition` validates definitions and fixed dependencies, freezes resources, and transfers definition bundles. A conversion helper previews and saves fixed parameter Candidates from compatible legacy versions.
- Development Evaluation commands and ledger for supported local batch and interactive profiles. The ledger records launch and Candidate identities, durable request results, system messages and bounded activity queries. Sealed runs support offline archives for saved report revisions and selected runtime evidence.
- Recorded event playback for an individual completed measurement in a supported SimCraft Evaluation. Desktop can open the frozen playback view from that measurement's report. Playback leaves the report unchanged.
- Start an independent simulation from an eligible sealed SimCraft measurement. Review the frozen inputs and simulated duration, then open the separate report from the selected measurement.
- Three [downloadable Desktop projects](https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0) for the wafer fab, automated chemistry lab and three-floor machining and assembly plant. Their controls and telemetry follow the English or Simplified Chinese language setting. In the plant’s new default preview, forklifts steer between the receiving bays and the warehouse rollers. Saved evaluations replay the original environment version.
- `optpilot init` creates an empty definition-v1 project. The public [factory dispatch comparison](docs/case-study-asteria.md) runs three policies on five matched seeds.
- `optpilot doctor` for local setup diagnostics, including JSON output.
- Explicit, bounded Docker/SSH service probes in `doctor`; default checks remain local and exported diagnostics omit raw connection output.
- `optpilot experiment report` for portable HTML or JSON comparison summaries, with optional evidence. Reports are not runnable project backups.
- Explicitly opted-in portable experiment bundles with frozen inputs, checksummed evidence, validation before restore and offline replay into a new store.
- Observed native/SSH Python runtime receipts and descriptive matched-case comparisons in reports. Imported or older results keep unknown runtime provenance explicit.
- Bounded run history, graph, version, trial and generation queries; exact summary counts and selected-trial evidence loading for large histories.
- Bounded worker output and descendant cleanup, including Windows Job Object containment for managed Core Python workers.
- Active read-query modules and shared content identities separated from run control and the retained Realm implementation, with compatibility and architecture checks.
- The retired private study CLI adapter is excluded from new Core distributions. Its source tests and the retained Python APIs remain available in the checkout.
- Locked quality tooling, commit-pinned GitHub Actions and source/artifact provenance checks in release workflows.
- An optional Optuna parameter generator and a synthetic inventory example with separate training and holdout evaluations.
- Versioned, transactional migrations for active experiment, resource and SSH-target databases. Compatible existing stores receive a verified backup before upgrade; newer or incompatible schemas are rejected. See [architecture and recovery](docs/architecture.md).
- English and Chinese READMEs, first-run and Desktop installation guides.
- Public contribution, support, security, conduct and roadmap documentation.

The macOS app is signed with Developer ID and notarized by Apple. The standalone Windows EXE is unsigned. Linux downloads include an AppImage and a DEB.

## 0.2.0 · 2026-11-29

- Core 0.2.0 published on PyPI.
- Desktop installers published for macOS Apple Silicon, Windows x64 and Linux x64.
- Desktop includes a managed Python runtime and dependencies for the bundled three-floor machining and assembly plant.
- Release assets include SHA-256 checksums. The macOS installer is ad hoc signed with notarization pending; the Windows installer is unsigned.

See the [0.2.0 release](https://github.com/MINDS-THU/OptPilot/releases/tag/v0.2.0) for the original release notes and assets. Core and Desktop are distributed separately and have different source/license boundaries.
