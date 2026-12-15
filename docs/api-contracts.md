# API and compatibility policy

OptPilot is pre-1.0. Public documentation describes the development checkout unless a feature is explicitly associated with a published release. A module being present in the wheel does not by itself make every function in it a supported extension point.

## Supported entry points

| Surface | Contract |
| --- | --- |
| `optpilot` / `python -m optpilot` | Commands and exit statuses documented in the [CLI reference](cli.md). Inspection/execution operations return JSON; `demo`, `init` and human-mode `doctor` use readable text. |
| `optpilot.experiment` | Documented discovery, review, execution, cancellation, saved-version and read-projection operations. Prefer the bounded browsing APIs for applications and the explicit complete operations for export. |
| `optpilot.experiment_bundle` | `preview`, `export`, `inspect` and `restore` for versioned portable run bundles. Restore never executes project code. |
| `optpilot.definition_validation` | Declaration checks and capability reporting for the development [definition format](definition-contracts.md). |
| `optpilot.definition_store` | Fixed version registration, derivation, verified reads and cross-object checks in the existing ledger. |
| `optpilot.definition_resources` | Fixed files/directories, verified resource reads and independent materializations. Runtime execution and access policy are separate implementation stages. |
| `optpilot.evaluation_ledger` | Development ledger APIs for launch allocation, confirmed admission and direct Candidate binding identities. These store trusted executor facts; they do not start programs or contact systems. |
| `optpilot.evaluation_queries` | Bounded author-side pages for new Evaluation records and explicitly requested evidence. Runtime program access still requires the execution service's authorization. |
| `optpilot.local_evaluation` | Explicitly approved local fixed-value batch and direct-program interaction deployment, original-run recovery, durable cancellation requests and bounded saved status. See the [local Evaluation API](local-evaluation.md) for its POSIX, Docker and trust requirements. |
| `optpilot.optuna_generator.propose` | Optional native parameter-generator adapter documented in the [Optuna guide](optuna.md); installing the extra is required, and reproducibility also depends on the Optuna version. |
| Project authoring | `optpilot.experiment.yaml`, packaged JSON Schema and semantic validation; [candidate](candidate-contracts.md) and [generator](methods.md) protocols. |
| External results | The versioned input format and binding behavior in [external results](external-results.md). Imported claims remain distinct from observed managed execution. |

Read [architecture](architecture.md) for owners and [query performance](query-performance.md) for cursor, truncation and evidence-loading rules. Runtime receipt, diagnostic, comparison-report and bundle documents carry explicit schema/format identifiers. Do not infer a format version from the package version.

`experiment.selection_for_run(store, run_id)` is the explicit full-selection read
for editing a saved run's settings. It reconstructs the effective selection from
the complete frozen review, including fixed candidates, generator/budget, cases,
execution settings, SSH target and resource budgets. It returns no trial records,
logs, evidence or private input values. The result is not the original authored
syntax: it keeps the shortest explicit instance prefix that, with the frozen
suites and deduplication, preserves the reviewed instance order. Suite-only
selections remain suite-only. Missing or inconsistent frozen reviews are errors;
clients must not fall back to clipped graph membership or current project files.

## Callback SDK exact system clocks

`optpilot.sdk.callback_adapter.CallbackAdapter` models may optionally implement
`advance_exact(state, target_system_time, emit) -> list[CallSnapshot]`. The SDK
then advertises the `exact_system_clock` extension. A Procedure calls
`advance_system` with `until: {from_system_time, to_system_time}`; Core checks the
starting clock and caps each confirmed step at the next scheduled Stop deadline.
The model may stop early to emit a new `operation_requested` message, including
at the current clock. It must keep emitted callback times ordered, stay within
the requested closed interval, and never let the model clock pass the target.
When the clock does not move, the step must emit a new operation request.
Callback state and messages are committed together, so replaying the original
advance identity returns the same boundary. Submit and cancel calls cannot move
the clock for models that implement this hook. Core accepts Stop ticks only
from the exact clock reported by that Advance's committed callback poll. This
capability currently applies to created external-clock Callback systems.
Repeated Stop scans use an indexed ledger query so a long run does not revisit
every earlier checkpoint at each tick.

An exact system-clock Stop can opt in to Core's elapsed-time threshold. It
reads a positive integer number of seconds from its fixed TaskInstance
parameters and checks elapsed system time at every confirmed one-second tick.

```json
{
  "compute": {"kind": "elapsed_system_time_at_least", "version": 1},
  "sources": {"seconds": {"kind": "parameters", "pointer": "/horizon_seconds"}},
  "schedule": {"every": {"clock": "system", "seconds": 1}}
}
```

Core commits one Stop computation with a raw Boolean for each confirmed tick.
The computation identifies the original Advance and poll and has no backend
execution attempts. The first true result requests normal measurement closure.
An unavailable source or invalid threshold leaves a failed computation.
Existing FunctionRef declarations retain their backend execution path.

## Changing a contract

Patch releases should preserve documented commands, parameter meanings, existing result fields and persisted identities. Adding optional fields is compatible: clients should read the fields they need and tolerate additional result fields. Deliberate breaking changes belong in a minor release with a changelog entry, affected examples and a migration or recovery path where stored data is involved. Pre-1.0 status does not justify silently discarding evidence.

Input validation may reject unsupported fields rather than silently ignoring them. CLI options, IPC requests, imported bundles and database schemas have different trust boundaries; compatibility does not require accepting malformed data. Cursor tokens are opaque and query/ledger-specific. They are continuation state, not durable identifiers to save across schema changes or copy between projects.

Frozen version IDs, content hashes, review identities and recorded attempt evidence are persisted contracts. Changes to canonical JSON, hashing domains or serialized inputs require explicit compatibility review. The shared primitives now live in `_content_identity.py`; `realm.refs` forwards the same objects for retained callers. Golden vectors from the previous release and old-ledger replay tests protect their bytes.

Database migrations are appended in order. Published SQL and checksums are immutable; never edit them to make a failing old store appear current. Newer incompatible stores must be refused before mutation. Raw SQLite tables are an internal persistence format, not a general extension API; use the documented operations rather than writing application rows directly.

## Retained and private implementation

Underscore-prefixed modules, worker wire frames, derived query indexes and internal controller methods may be refactored while preserving their public and persisted contracts. The older Realm/retained-study Python paths remain distributed for existing consumers and tests. They are not automatically deleted or advertised as the current command line. Deprecating one requires a caller inventory and a separate compatibility decision.

`test_active_architecture.py` follows local static imports from active CLI/API and worker entry points and rejects dependencies on retained Realm controllers. It also checks hash compatibility and retained forwarding imports. This guard covers static imports and explicitly registered standalone workers; it does not prove the absence of arbitrary dynamic imports or establish that all unreached code can be removed.

New features should extend an existing owner, expose a small documented contract and include a real failure/recovery test. Keep dependency changes optional when only one integration needs them. Do not introduce a second execution engine or a parallel source-of-truth store just to simplify one adapter.
