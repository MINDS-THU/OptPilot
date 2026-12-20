# Abstraction definition contracts

Core can validate, save and read the eight definition-v1 types. It can also
freeze files and directories referenced by those definitions. Definitions and
resources share the existing experiment database. These authoring commands do
not run programs or connect to systems. The [local evaluation guide](local-evaluation.md) describes the runtime and its prerequisites.

## Document format

| Field | Value | Meaning |
| --- | --- | --- |
| `$schema` | `https://optpilot.io/schemas/definition-v1.schema.json` | Selects this exact document format. The URI identifies a bundled schema; validation does not fetch it. |
| `kind` | One of the types below | Selects the payload contract. |
| `spec` | JSON object | The fields of that type, as defined in the design. |

All three fields are required. Extra envelope fields are rejected. For example:

```json
{
  "$schema": "https://optpilot.io/schemas/definition-v1.schema.json",
  "kind": "EnvironmentInterface",
  "spec": {
    "operations": {
      "simulate": {
        "arguments_schema": {"type": "number"},
        "result_schema": {"type": "number"},
        "call_mode": "proactive"
      }
    },
    "events": {}
  }
}
```

| Persisted definition kinds | Payload |
| --- | --- |
| `EnvironmentInterface` | Named operations and events. |
| `Environment` | Interface reference, implementation, mode, configuration and backends. |
| `Task` | Interface reference, parameters, decisions, context and evaluation functions. |
| `TaskInstance` | Task reference, parameter values and background conditions. |
| `Candidate` | Implementations for fixed Task versions, each with value or program bindings. |
| `CandidateGenerator` | Program and fixed options. |
| `TaskSuite` | Name and Task Instance references. |
| `Evaluation` | Instances, participants, assignments, environments, procedure, permissions, trials, budget and report. |

`RuntimeSettings` is also a valid `kind` for validation. It contains launch settings
and is **not** a ninth persisted definition type.

### Callback event source references

An `EnvironmentInterface` Event may declare `source_references` when a callback
contains native IDs that should not appear in the public event. Each declaration
names the native ID array, the public message-ID array, the source event and its
identity field. The public Event schema must require a string array for the
message-ID field and omit the native ID field; the source event schema must
require a string identity field.

For example, `cargo_loaded` can declare that its native `arrival_ids` refer to
earlier `vehicle_arrived.data.arrival_id` values. The Callback provider replaces
those IDs with the referenced messages' IDs in that recipient connection's
outbox. It retains the raw native callback and the resolved per-connection map
as private source metadata. Core accepts that map only when the target messages
are authenticated earlier records from the same provider stream.

## CLI and Python API

| Command | Result |
| --- | --- |
| `optpilot definition validate FILE [--json]` | Reads a JSON definition and returns exit status 0 if its declaration is valid, otherwise 1. JSON output contains `valid`, `errors` and `path`. |
| `optpilot definition validate FILE --store STORE [--json]` | Also resolves fixed versions and resources and checks relationships and known parameter values. |
| `optpilot definition freeze PATH --store STORE` | Freezes a file or directory and prints its FileRef or DirectoryRef. |
| `optpilot definition save FILE --store STORE --id ARTIFACT_ID [--name NAME]` | Checks fixed dependencies, saves the definition and prints its immutable version reference. |
| `optpilot definition save FILE --store STORE --id ARTIFACT_ID --base VERSION --summary TEXT` | Saves a revision with an explicit derivation from a version of the same artifact and kind. |
| `optpilot definition show VERSION --store STORE` | Verifies and prints the saved document, metadata and any derivation. |
| `optpilot definition schema` | Prints the envelope and payload schema. |
| `optpilot definition schema --name common` | Prints the shared reference, source, projection and scheduling schemas. |
| `optpilot definition schema --name directory` | Prints the fixed directory-manifest encoding schema. |
| `optpilot definition capabilities` | Lists the capabilities of the installed Core version. See [Capability reference](#capability-reference) for their scope. |
| `optpilot definition bundle export FILE --store STORE --root VERSION [--root VERSION ...]` | Exports fixed roots and their complete definition/resource dependency closure to a new ZIP file. |
| `optpilot definition bundle inspect FILE` | Validates all archive contents without importing or executing them. |
| `optpilot definition bundle import FILE --store STORE` | Imports verified fixed content in one transaction; exact repeated imports are accepted. |

Validation errors include the JSON path and schema path. Duplicate JSON keys,
nonfinite numbers and non-JSON Python values are rejected. The schema files are
included in the Python distribution and resolved locally.

```python
from optpilot.definition_validation import (
    detect_document_format,
    require_definition_document,
    validate_definition_document,
)

result = validate_definition_document(document)
if not result.valid:
    print(result.to_dict())
require_definition_document(document, config_path="environment.json")
```

`detect_document_format` returns `definition-v1` for the exact marker, with full
definition validation still required. Without a marker it returns
`experiment-legacy` only if the existing experiment schema accepts the document.
Unknown explicit markers are errors. The existing `apiVersion` string in legacy
projects is preserved; it is not repurposed to select this new format.

`optpilot validate` and `optpilot schema` retain their existing experiment-project
behavior. See the [CLI reference](cli.md).

### Starting a project

A new project starts with an empty definition ledger. A modeling request saves
an `EnvironmentInterface` and an `Environment`. The interface declares operations
and observable events. The environment implements a specific version of that
interface, through either a simulation or a connector to an existing system.
A viewer belongs to that implementation.

After an optimization or comparison objective is specified, a `Task` references
the exact interface version and selects its allowed operations, events and
decision modes. A task can be reused across implementations of that interface.
The evaluation selects the concrete implementation. The project graph draws
these stored dependencies and distinguishes them from revision ancestry.

In a trusted SimCraft project with a self-contained HTML viewer, run

```sh
optpilot simcraft register --project . --store .optpilot/experiments --name scene --file view/index.html
optpilot definition graph --store .optpilot/experiments
```

Repeat `--file` for each additional program, data file or asset required by the
model or viewer. Registration includes the entry module and `workbench.json`.
For a passive model, declare `INTERFACE.operations = {}`, at least one named
measurement event, `BINDING.operations = []` and no gateway. Pass an empty
policy mapping to `run(model, initial, {})`. Emit named `event` and `data` rows
from `finish(runtime)`. Adding a decision later requires an interface with the
corresponding operation.

### Inspect and run a SimCraft model

The [Core 0.3.0 source](installation.md#core-from-source) includes a queue example in `catalog/simcraft_queue`.
It uses one SimCraft model for standalone execution and external control. Install the
example's optional SDK for execution. The example keeps SDK imports inside its
runtime functions, so you can inspect the contract using Core alone.

From the repository root, run this code in an interpreter with OptPilot and
the pinned SDK installed.

```python
from catalog.simcraft_queue.simulation import model
from optpilot.simcraft import describe, run

contract = describe(model)
print(contract["interface"]["kind"])  # EnvironmentInterface

capacities = iter([1, 2, 1, 2])
trace = run(model, model.INITIAL, lambda observation: next(capacities), limit=4)
print(trace["metrics"])  # completed 6, backlog 0, waiting 10
```

`describe` wraps the model's `INTERFACE` as a v1 definition without starting
the simulation. `INITIAL_SCHEMA` and `BINDING` stay separate. This example's binding
names the `build` entrypoint, one gateway, one `on_request` operation, the
clock unit `s` and a positive horizon. Declare a single event type. Keep
schema dependencies local. The bridge never downloads external references.

`run` requests external control through `build(initial, external=True)`.
The policy receives a JSON copy of the public observation. Its reply must
satisfy both the action and immediate acknowledgement schemas before dispatch.
At the horizon, `finish(runtime)` returns a JSON object with an `events` array
and any model measurements. The bridge adds the operation, contract digest
and a decision trace with times, actions and observation digests. It closes
the runtime on success or failure.

Use trusted Python code. This in-process check creates no Evaluation or ledger
records. The default limits are 100,000 decisions and 60 wall-clock seconds.
The deadline is checked between calls. To interrupt a policy that never
returns, run it in a separately supervised worker with a process timeout.

### Import a trusted SimCraft project

The packing cell example in `catalog/simcraft_dispatch`
uses separate policies for lane selection and staffing. On a POSIX host,
run `uv run --with simcraft-worlds==0.2.0a1 python -m catalog.simcraft_dispatch.run`
from a source checkout. Two connections share the same clock, hand off control
and recover a pending request after the provider restarts.

```python
from optpilot.simcraft import load_project, register_project, run

project = "catalog/simcraft_dispatch/simulation"
with load_project(project) as model:
    trace = run(model, model.INITIAL, model.POLICIES)
    print(trace["metrics"])  # remaining 3
saved = register_project(project, "packing-store", name="packing")
print(saved["interface"], saved["environment"])
```

Both functions execute project code. Review dependencies first. Registration
checks both build modes, records the installed SDK digest and freezes the
manifest, Python entrypoint and package initializers. List additional helper
and data files in `files=[...]` using project-relative paths. The returned
interface and Environment versions can be reused in Tasks and Evaluations.

SimCraft 0.2.0a1 supports one external gateway per Coordinator. Sequential
choices at that gateway may use `BINDING.operations` and a mapping of operation
names to callables. The gateway's `context.operation` selects the policy.
This profile returns named event rows with `event` and `data`. For live
delivery, map public event names to distinct `session.port` outputs in
`BINDING.event_sources`. Omit the mapping for a final report at the horizon.
The Callback host requires deterministic models without external effects.
It restores committed inputs and checks the public history before continuing.

### Share an independently running simulation

On POSIX, `optpilot.simcraft_service.register_service` prepares a private
factory directory and returns a `service_command` plus fixed Core definitions.
Start that command separately. The simulation owns the clock and persisted
requests. A local Unix socket connects one trusted Core coordinator to the
factory. Multiple logical connections share the same active transport.

After the first Evaluation creates a system, use
`connect_environment(store, environment, system_id)` with its original
Environment version and host. Core requires the original create receipt
in the same store. Connecting preserves the system clock. A fresh create
request starts another system. To resume after a service restart, reuse the
same directory, launch command, coordinator and request IDs.

Run `uv run --with simcraft-worlds==0.2.0a1 python -m catalog.simcraft_dispatch.factory`
for a four-system example with control transfer and recovery of unconfirmed
advances. See “Run an independent simulation service” in `catalog/simcraft_dispatch/README.md`
for setup, trust requirements and teardown. This local integration is
limited to deterministic simulations.

## Convert a legacy parameter Candidate

Use the fixed version IDs of a saved legacy Candidate, the legacy Task that
accepted it, and an authored definition-v1 Task in the same ledger. Choose the
target operation and a new Candidate artifact ID. Preview shows the proposed
Candidate, the legacy defaults it used, the expected fixed version ID and the
plan ID to use when saving it.

```bash
optpilot definition convert-candidate preview "$legacy_candidate" \
  --legacy-task "$legacy_task" --task "$new_task" --operation submit \
  --id converted-candidate --store "$store"
optpilot definition convert-candidate apply "$legacy_candidate" \
  --legacy-task "$legacy_task" --task "$new_task" --operation submit \
  --id converted-candidate --store "$store" --plan-id "$reviewed_plan_id"
```

The helper handles authored parameter Candidates without files, resource
requirements or generated provenance. The new Task must have one decision
that accepts the resolved values directly as arguments to the chosen proactive
operation. The user supplies the new Task, including its argument scope and
scoring behavior. Program and agent Candidates, mapped values and Tasks with
multiple decisions require a hand-authored binding.

Apply checks that the current inputs reproduce the reviewed plan before saving.
`definition show` and definition bundles preserve the legacy source version IDs
along with the converted Candidate. The bundle contains the new definition
closure, with source IDs as provenance. Legacy Study and Trial data remain
available through the experiment commands. The Python API is available as
`optpilot.legacy_candidate_conversion.preview` and `apply`.

## Fixed resources and versions

| Reference | Identity and behavior |
| --- | --- |
| FileRef | `{"class":"File","ref":"blob:sha256:…"}`; existing file-content hash rule. |
| DirectoryRef | `{"class":"Directory","ref":"directory:sha256:…"}`; canonical manifest of relative paths, file contents, executable flags and empty directories. |
| VersionRef | `v-` followed by 64 lowercase hex digits; identifies the saved definition and its metadata. The document contains this ID, not a mutable artifact name. |

Freeze source directories and data files first. Save definitions in dependency
order, using the returned fixed IDs in their typed reference fields. Display
names and artifact IDs are save arguments, outside the document's `spec`.
Saving identical content and metadata returns the existing version. Changing
either creates a new version; previous versions retain their contents.

```python
from optpilot.definition_resources import freeze_directory, materialize_resource
from optpilot.definition_store import register_definition, read_definition

source = freeze_directory("./ledger", "./adapter-source")
# Set the Environment's implementation.source to source, and its
# environment_interface to an already registered interface version.
saved = register_definition("./ledger", environment_document,
                            artifact_id="factory-simulation", name="Factory simulation")
restored = read_definition("./ledger", saved["ref"], expected_kind="Environment")
materialize_resource("./ledger", source, "./adapter-copy", writable=True)
```

`materialize_resource` creates a new destination. Its default is a read-only
copy; `writable=True` creates an independent editable copy. Reads verify stored
digests. Directory capture preserves full paths and empty directories, rejects
symlinks and special files, and detects changes during capture. Materialization
rejects names that collide on the destination filesystem. A standalone FileRef
contains bytes only; executable flags belong to directory entries.

To revise existing source files from a saved snapshot, use
`optpilot.definition_store.save_definition_file_revision(store, base_ref=...,
summary=..., edits=...)`. This operation works even after the original working
directory has been removed. Each edit supplies four fields.

| Field | Value |
| --- | --- |
| `resource` | The hash reference string of a directory or file directly used by the base definition. |
| `path` | An existing relative file path inside that directory, or the empty string for a standalone file. |
| `expectedBlob` | The original file's blob reference, verified against the selected version. |
| `text` | The complete replacement UTF-8 text. |

Use a nonblank change summary and up to 32 changed files. Each original and
replacement file is limited to 256 KiB, with a combined 1 MiB limit on the new
text. All changes and the derived version commit in one transaction. References
to the same resource within this definition move together. Other definitions,
including evaluations, retain their fixed references. The operation preserves
other directory entries and executable flags and never runs the edited code.
An identical retry with the same base and summary returns the existing revision.
An incompatible derivation raises `DefinitionFileRevisionError` with code
`conflict`. Saving from a historical version is allowed.

The author APIs operate on the caller's local store. Runtime file permissions,
network restrictions and program isolation are implemented by the execution
service and selected backends, separately from these authoring APIs.

`validate_saved_definition(store, document)` returns path-qualified issues
without saving a version. `validate_runtime_settings(store, runtime_document,
evaluation_ref)` additionally checks participant roles and backend names against
the saved Evaluation. It does not contact those backends.

`preflight_evaluation(store, evaluation_ref, runtime_document, profile=..., environment=...)`
in `optpilot.evaluation_preflight` checks a fixed Evaluation and independent
RuntimeSettings against the static rules for the `batch` or `interaction`
profile. It returns path-qualified `validation` and, when that passes, `support`
results. Supply the authored Environment name when selection is ambiguous.
Optional runtime providers and their capabilities are checked separately by a
trusted deployment at launch.

`evaluation_page(store, evaluation_version=..., limit=..., cursor=...)` in
`optpilot.evaluation_queries` pages run history for a fixed Evaluation version.
Its cursor belongs to the selected store and version. It returns allocation,
admission, rejection, activity end and sealing as separate recorded facts. The
page contains run metadata rather than runtime configuration or provider evidence.

`evaluation_report(store, evaluation_version, evaluation_run_id, revision=...)`
in `optpilot.evaluation_queries` reads the exact frozen report revision for a
run of that Evaluation. A report includes assignment rows, individual saved
scores and a separate aggregate state. The aggregate can be pending,
unconfigured, a JSON value, or an error. A JSON value can be `null`.
The response returns `status: "too_large"` if the saved report rows and result
together exceed 256 KiB. Reads use the existing ledger and never compute results.

## Portable definition bundles

`optpilot.definition-bundle.v1` carries saved definitions, their transitive typed
dependencies and derivation bases, and the FileRef/DirectoryRef bytes they use.
It preserves fixed version IDs, artifact IDs, revision numbers, derivation
summaries and timestamps, file contents, executable flags and empty directories.
Unrelated store content is excluded. It contains no Evaluation run, Trial, Call,
Measurement, execution journal, RuntimeSettings or credential-store record.
Legacy run bundles retain their separate `optpilot experiment bundle*` commands.

```python
from optpilot import definition_bundle

definition_bundle.export("./ledger", [evaluation_ref], "./definitions.zip")
summary = definition_bundle.inspect("./definitions.zip")
definition_bundle.import_bundle("./definitions.zip", "./new-ledger")
```

Export refuses an existing output and creates a private archive on POSIX.
Import checks the exact format, JSON and ZIP structure, member checksums,
definition identities, typed dependencies and resource manifests in a temporary
store before opening the destination. It never extracts archive paths, imports
Python modules from the archive, runs source code or contacts a backend. Import
does not install interpreters, packages, container images or external services.
Successful inspection means the fixed content is consistent, not that an
Evaluation is ready to execute. The producing Core version is informational;
the accepted format and definitions are validated by the receiving Core.

New and existing destination stores are supported. An exact identity, revision
and provenance match is idempotent. Conflicting bytes, artifact kinds, revision
numbers or derivation metadata fail; import never renumbers versions or
overwrites them. All definition and resource changes roll back together on
failure. If destination initialization has already occurred, an empty store
may remain after an import failure. Malformed archives are rejected before
destination initialization.

Nonempty formal `BackendBinding.credentials` maps are rejected by both export
and import. Create a separate definition without those credential bindings for
sharing; silently redacting a saved definition would change its identity.
Business JSON and resource bytes remain exact data: the bundle API does not
scan or redact secrets embedded in configuration, code or data files. Select
only content intended for transfer.

Archives allow at most 10,000 members, 64 MiB per resource, 16 MiB for each
metadata JSON member and 512 MiB total decompressed content. Duplicate members
or JSON keys, links, special files, unsafe paths, nonfinite JSON numbers,
unsupported compression, missing dependencies and extra content are rejected.
`inspect` returns `integrity_verified: true`, `producer_authenticated: false`
and `executed: false` on success. Checksums verify content integrity; they are
not a signature identifying the producer.

## Validation boundaries

| Checked now | Execution-stage checks |
| --- | --- |
| Required fields, types, variants and embedded JSON Schema syntax | Adapter configuration and initialization schemas returned by `describe` |
| Fixed version existence, expected kinds, dependency contents and resource digests | Available interpreters, resolved dependencies and program isolation |
| Candidate decision coverage, unique Task implementations, information groups, fixed values and invocation modes | Actual values generated by programs; map and permission function results |
| Task Instance parameters, preparation arguments and program options | Dynamic system conditions and operation completion |
| Operation/event names, source and trigger declarations | Actual streams, evidence boundaries and source availability |
| Evaluation memberships, assignments, trial grants and RuntimeSettings backend links | Procedure-selected Environment compatibility, actual runtime permissions and enforced budgets |

Business JSON is treated as data, even when its keys resemble schema keywords.
External JSON Schema references do not cause network access. Declaration
validation accepts them; if checking a known value needs an unavailable external
schema, dependency validation reports a missing-schema error. This version has
no external-schema import API.

## Capability reference

| Advertised capability | Implemented scope |
| --- | --- |
| `definition.validate` | Offline declaration validation. |
| `definition.validate_links` | Fixed dependencies and static relationships, including runtime configuration links. |
| `definition.create` | Create the first version of an artifact. An identical retry returns that first version even after later revisions. |
| `definition.save`, `definition.read` | Immutable registration, derivation and verified reads. |
| `definition.page` | Bounded author inventory, filterable by definition kind. Version metadata includes the base version when present. Use an exact read for dependencies and contents. |
| `definition.relations.page` | Direct dependents or direct revisions of a fixed version. |
| `definition.graph.page` | Verified definition versions and their outgoing references, with revision history separate from dependencies. |
| `definition.convert_candidate.preview`, `definition.convert_candidate.apply` | Preview and save a fixed-value Candidate from legacy parameters. |
| `runtime_settings.validate` | Offline schema, fixed-reference and participant-role checks against a saved Evaluation. |
| `evaluation.preflight` | Static support checks for the selected runtime profile and Environment. |
| `evaluation.page` | Bounded run history for a fixed Evaluation version, with separate lifecycle facts. |
| `evaluation.report` | Exact saved report revision for a run of the fixed Evaluation, within a size limit. |
| `evaluation.requests` | Record executor requests before dispatch and reconcile their results. |
| `evaluation.activity.page`, `evaluation.activity.detail`, `evaluation.activity.measurement.page` | Read saved activity for one run, inspect a record and page through the executions used by a measurement. |
| `evaluation.search.overview`, `evaluation.search.page`, `evaluation.search.detail` | Inspect a CandidateGenerator's search history, including trial feedback and candidate selections. |
| `evaluation.shared.page` | Bounded read-only saved connections and membership evidence for a shared system. |
| `evaluation.shared.preflight` | Static checks for a fixed shared member; no execution approval, connection or native readiness claim. |
| `evaluation.local` | Explicitly approved, bounded independent local deployment. See the [local deployment API](local-evaluation.md). |
| `evaluation.local.shared` | Desktop's bounded owner/peer Callback controller in one ledger, with separate registration, approval, pause, resume and cancellation. See [shared deployment](local-evaluation.md#shared-callback-systems-in-desktop). |
| `resource.freeze`, `resource.read`, `resource.materialize` | Fixed files/directories and separate local copies. |
| `definition.bundle.export`, `definition.bundle.inspect`, `definition.bundle.import` | Fixed definition/resource archives with offline validation and atomic content import. Runtime state is outside this format. |

Legacy graph, version and draft APIs retain their original format. They exclude
new definition records from lists and reject a new version passed to an old
single-version API. Advertised execution capabilities still require their own
scope checks, fixed provider review and explicit execution approval.

The material contract fixtures in `tests/fixtures/definition-v1/material/` preserve
the approved design payloads. Their symbolic references are examples, not installed
resources. Storage tests resolve those aliases into fixed local references;
they do not claim that the example's Adapter, generator or backend already run.
