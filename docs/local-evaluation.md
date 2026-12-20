# Local Evaluation deployment API

`optpilot.local_evaluation` exposes a bounded execution path for the development
definition format. Discover it through the `evaluation.local` capability. The
calling application must obtain explicit approval to execute the fixed
Environment Adapter and Evaluation procedure before calling `prepare` or
`resume`. Those two programs run as the local user in trusted POSIX hosts.
FunctionRefs, batch simulation work, interactive Candidate and Generator programs use
their selected Docker providers.

The `batch` profile supports fixed ValueBindings and rejects RuntimeSettings
Backend overrides. The `interaction` profile supports direct Candidates with
ValueBindings or ProgramBindings and an independent create-mode Callback
Environment without Backend bindings. Program participants share one exact
builtin Candidate Docker Backend. Value-only participants require no Candidate
Backend. The profile supports initial Background condition checks on evidence
collected before a measurement starts. An Evaluation with at most one direct
participant may set admission or hard `docker_execution_count` limits when each
Docker provider involved explicitly enables the meter. The same interaction
profile also supports Generator trials through one exact builtin Generator
Docker provider, as described below. On this independent `evaluation.local`
path, tools, connect/shared systems, Background preparation and
programs, and Background checks scheduled after measurement start are currently
unsupported. Static interaction checks also enforce the existing observation
and scheduling scope.
Passing static preflight does not establish native readiness.
A POSIX host is required; macOS Docker Desktop is usable when its
selected daemon is Linux and the fixed images are available. Windows has no
local controller implementation in this API.

For batch runs, the fixed Environment must declare the exact current Core Docker
BackendBinding, including its original provider state directory, resource
ledger, image, executable and options. The controller verifies that binding;
it does not replace it with a newly inferred provider. Its Docker executable
must resolve to the executable selected by the operator for function execution.
Core does not resolve credentials for this deployment.

For interaction runs with ProgramBindings, RuntimeSettings must select exactly
one credential-free `CandidateDockerBackend` binding for all program
participants, with no unused Backend or role override. The original state
directory and resource ledger in that binding remain unchanged. Its fixed
image, executable and channel caps must match the operator's Candidate
deployment. The controller verifies the binding against the current Core
implementation before initializing its journal. Value-only interaction runs
have empty RuntimeSettings Backend selections and omit the `candidate`
deployment field.

For interaction Evaluations containing CandidateGenerators, every Generator
participant selects only `generator` in RuntimeSettings and all select the same
single Backend key. That binding must match the current Core builtin
`CandidateDockerBackend` source, canonical Python executable and fixed config.
Direct Candidate participants may coexist only when all their bindings are
values and they have no runtime Backend selection. This Generator path does not
support Background work or checks, tools, shared/connect systems, extra Backends,
or a Candidate Docker deployment. RuntimeSettings remain unchanged, including
the Generator provider's original state directory and resource ledger.

Generator budgets may be empty or contain only `trial_count` limits, with
`hard` or `admission` enforcement and Evaluation or participant scope. Core
charges each admitted trial identity once in the same transaction that checks
the limit; exact retries do not charge again, and cancellation does not refund
an accepted trial. These limits do not bound Generator program count or elapsed
time. Local Generator trials do not support execution-count or wall-time budgets.

## Shared Callback systems in Desktop

The separate `evaluation.local.shared` capability enables Desktop's bounded
shared controller. One group registers one create-mode owner and at most one
connect-mode peer in the same experiment ledger. Each member selects one fixed
Evaluation, its complete RuntimeSettings and exactly one Callback Environment.
The peer must use the original owner's confirmed system ID, interface and
Callback program. Its fixed connect configuration contains only `system_id`.
Static preflight and saved shared-record browsing remain separate capabilities;
neither grants permission to connect or execute.

The shared path supports direct Candidates. Program participants require one
exact builtin Candidate Backend per member; value-only members have no Candidate
Backend selection. Budgets, Generator trials, Background work, tools, additional
Backends and periodic system-clock checks are outside this deployment scope.
It uses the trusted POSIX host and fixed Docker providers described above.

The two members see the same evolving system. For example, if the owner
processes two queue events and hands over to the peer, the peer sees the queue
left by the owner. Each member can record its own measurement and score. To
compare two Candidates from identical starting conditions, run independent
systems with the same initialization.

In Desktop's run setup, choose **Interactive** and **Shared local group**.
Choose the member under **Shared role**, then use **Check owner configuration**
or **Check peer configuration**. These checks use
`evaluation.shared.preflight`. The result applies to the selected role and
definition only. Changing roles or returning to independent execution clears
the previous result. A successful static check still requires provider review
and execution approval.

1. Review the owner's fixed definition and provider images, then register the
   group. Registration alone does not start an Evaluation.
2. Explicitly approve execution and resume the owner. After its system is
   confirmed, select a fixed peer definition that refers to that same system.
3. Confirm that reference, review the peer's providers, and prepare its original
   registration. Commit requires explicit execution approval. Committing a peer
   into a paused group leaves the controller paused; resume it to coordinate work.

Pause stops controller coordination; it does not mean the runs are cancelled or
their resources have been cleaned. Cancelling only the peer while paused also
leaves the group paused. Resume coordination to finish that cancellation and
allow the owner to close after the peer disconnects. Desktop restores the same
group and pending operation after restart; uncertainty must be resolved using
the original identities rather than creating replacement runs.

The shared capability is separate from the independent Python deployment API
below. Existing installed clients need a build containing
the shared controller before they can expose this entry.

## Review and approval

```python
from optpilot.local_evaluation import inspect_local_deployment

review = inspect_local_deployment(
    store,
    evaluation_ref=fixed_evaluation_ref,
    runtime=runtime_settings_envelope,
    profile="batch",
    environment=selected_environment_name,
    deployment={
        "initializationSchema": initialization_schema,
        "functions": {
            "imageId": immutable_image_id,  # sha256:<64 lowercase hex digits>
            "dockerCommand": "/usr/local/bin/docker",  # optional; defaults to docker
            "timeoutSeconds": 30,
            "maxOutputBytes": 65536,
        },
    },
    state_dir=absolute_controller_directory,
)
```

`environment=None` selects the Environment only when the Evaluation declares
exactly one. An explicit empty string is a valid authored Environment name.
`initializationSchema` describes the Adapter's initialization input; it is an
explicit trusted deployment choice and is not inferred from Task parameters.
`runtime` is the complete RuntimeSettings definition envelope.

For `profile="interaction"` with ProgramBindings, include a separate
`candidate` object alongside `functions` and `initializationSchema`:

```python
candidate_deployment = {
    "imageId": immutable_candidate_image_id,
    "dockerCommand": "/usr/local/bin/docker",  # optional; defaults to docker
    "timeoutSeconds": 600,
    "maxLineBytes": 1048576,
    "maxStderrBytes": 65536,
    "maxMessages": 100000,
    "maxJournalBytes": 67108864,
}
```

These values are compared with the selected RuntimeSettings Backend config;
review does not rewrite RuntimeSettings or move its provider into a new
controller directory. Candidate timeout is finite and in `(0, 86400]` seconds.
The integer bounds are 256–1048576 for `maxLineBytes`, 256–262144 for
`maxStderrBytes`, 1–100000 for `maxMessages`, and 1024–67108864 for
`maxJournalBytes`. Candidate channels do not use the function-only
`maxOutputBytes` field. The batch deployment rejects the `candidate` object.

For a Generator Evaluation, use a `generator` object with the same image,
executable and five caps instead of `candidate`. It may additionally specify
`nativeEngineReads` as a boolean, matching the fixed Backend's mode. The
`generator` object rejects `meterExecutionCount`, including `false`, and the
`functions` deployment must not enable execution counting. Batch deployments
reject `generator`. Review prepares each Generator's actual program, options,
minimal Generator SDK and granted trial instances without starting it. Static
preflight verifies the builtin source identity without writing provider or
Evaluation records; native image/daemon readiness remains a separate review.

The generated Candidate publication API still accepts any definition permitted
by its schema and original resource grants. A published ProgramBinding is not
executed by this local Generator path: `start_candidate` returns
`unsupported` with code `candidate_start_unavailable` before admitting its
Candidate actors or submitting native work. Fixed-value Candidates continue
through the normal trial, feedback, finish and final-selection services. All
services retain the original Evaluation permission checks.

For an interaction Evaluation with a `docker_execution_count` budget, add
`"meterExecutionCount": True` to the `functions` deployment. A ProgramBinding
also requires this flag in the `candidate` deployment. The matching fixed
Candidate Backend config must set `meter_execution_count` to `true`. The fixed
Evaluation declares the limits. Core reserves FunctionRef capacity before
dispatch and reserves capacity for all of a Candidate's ProgramBindings together
before admitting the Candidate. Each confirmed container start counts once, and
final usage must reconcile before the report can seal. Counting across multiple
participants or shared systems is outside this local profile.

Review returns `validation`, `support`, `readiness`, `ready`, `environment`,
`deployment` and `deployment_id`. Validation failure leaves `support` and
`readiness` unset as applicable. Unsupported inputs leave `readiness` unset.
The static checks are available on Windows. If they pass there, review returns
a readiness error and no deployment ID. It creates no controller state and
contacts no providers.
`ready` is true only when the declarations, supported scope, exact provider
identities and current readiness all pass. A failed provider resolution can
leave `deployment_id` unset.

Review never allocates an Evaluation run or invokes authored Adapter,
procedure, Candidate, Generator, FunctionRef or simulation entrypoints. It may freeze Core source
resources, initialize private provider journals, identify the trusted Python
interpreter and inspect the local Docker daemon and images. These operations
are deployment checks, not proof that the Evaluation has executed.

Interaction review prepares each actual ProgramBinding with its fixed options
and SDK dependency without submitting it. It freezes and validates the
Callback host source, Environment program, initialization schema and trusted
interpreter. Launch adds only the allocated run ID to that reviewed host
configuration; first startup and recovery both validate those exact bytes
before starting the host process.

The Generator binding, description and Docker executable hash are included in
the deployment identity and rechecked on recovery. The controller reconstructs
the original provider and passes it to the existing interaction runner. Generator
actors and submissions retain their service-journal-derived identities; cancel
and recovery reconcile those original executions rather than allocate replacements.

The opaque `deployment_id` binds the exact inputs, controller directory,
fixed provider identities and trusted runtime. The calling application presents
the fixed version and deployment for approval, then passes that same ID to
preparation. A new directory or changed provider requires another review.

## Prepare, drive and recover

```python
from optpilot.local_evaluation import (
    prepare_local_evaluation, resume_local_evaluation,
)

prepared = prepare_local_evaluation(
    store,
    state_dir=absolute_controller_directory,
    run_id=stable_run_id,
    evaluation_ref=fixed_evaluation_ref,
    runtime=runtime_settings_envelope,
    profile="batch",
    environment=selected_environment_name,
    deployment=review["deployment"],
    expected_deployment_id=review["deployment_id"],
)

# Execute this blocking operation in an application-owned worker.
status = resume_local_evaluation(
    state_dir=absolute_controller_directory,
    run_id=stable_run_id,
    cancel_event=controller_should_stop,  # optional callable returning bool
    poll_seconds=0.05,
)
```

Preparation validates the review again, claims the run's unique local owner,
atomically saves the original manifest and allocates the exact run in the
existing Evaluation ledger before authored execution. It returns saved status. Identical retransmissions reuse the same
allocation; changed inputs or approval identity are rejected. If preparation
is interrupted after manifest persistence but before ledger allocation,
resuming the manifest completes that original allocation. If interrupted before
the manifest is saved, repeat preparation with the same run, directory and
review identity. The ownership record prevents another directory from claiming
that run during the interruption.

`resume_local_evaluation` accepts the original controller directory and run ID.
It reconstructs and verifies the approved providers, drives that run and
reconciles original native submission identities. A nonblocking file lock
allows one active driver for the directory. A separate ownership record and
lock under the ledger's `.local-evaluation-owners` directory also prevent
concurrent preparation of the same run in different controller directories.
Another driver or conflicting owner is rejected before execution. Keep the
ownership records, manifest, provider journals, original Core sources and
Python environment for recovery; an upgrade is not permission to replace the
original execution identity.

The Docker execution provider stores observations in the `evidence` table of
its private `execution.sqlite3` journal. Every observation retains its own
`sequence` and `observed_at`. Legacy rows and evidence other than inspections
store UTF-8 JSON as SQLite TEXT. When `nativeEngineReads` is enabled for
Functions, new inspection rows use SQLite BLOB if compression saves space.
The BLOB begins with the version byte `b'Z'` followed by one zlib level 1 stream
containing the exact JSON bytes. The journal decoder checks the format and
enforces a size limit.

For local diagnostics, register `evidence_json` as a SQL function on the
connection before applying SQLite JSON operators to `evidence.value`. It
returns the original JSON text for both storage forms.

```python
from optpilot._docker_execution_journal import evidence_json

db.create_function("optpilot_evidence_json", 2, evidence_json, deterministic=True)
rows = db.execute("""
    SELECT sequence, observed_at,
           json_extract(optpilot_evidence_json(kind, value), '$.State.Status')
    FROM evidence WHERE kind='inspection' ORDER BY sequence
""")
```

The saved profile determines which runner resumes. Interactive recovery uses
the original Candidate provider journal and reconciles its existing native
container, messages and submissions. Stopping a controller does not authorize
a new Candidate execution in place of an unknown original execution.

`cancel_event` stops only the current controller and releases its transports.
It does not request cancellation of native work. A process exit, lost
controller or provider communication error also does not prove native
termination. Resume uses the original run to reconcile those facts.

`launch_local_evaluation` is a synchronous convenience operation with the same
arguments as preparation, plus `cancel_event` and `poll_seconds`. It prepares
the approved inputs and then resumes that same run. Applications that create
background workers should use the separate preparation and resume operations
so the launch identity is durable before spawning a worker.

## Cancellation and saved status

```python
from optpilot.local_evaluation import (
    local_evaluation_status, request_local_evaluation_cancel,
)

requested = request_local_evaluation_cancel(
    state_dir=absolute_controller_directory, run_id=stable_run_id,
)
status = local_evaluation_status(
    state_dir=absolute_controller_directory, run_id=stable_run_id,
)
```

Cancellation persists a request for the exact run and returns the saved status
plus `accepted`. Repeated requests retain the original request time. An active
driver sends cancellation to the original procedure backend and continues
reconciling native termination and cleanup. If no driver is active, resume the
same run to process the request.

`cancel.requested_at` is intent. `cancel.settled_at` is recorded only after
the ledger is sealed, or after a launch is rejected before any startup attempt.
Cancellation after an uncertain startup remains pending. A provider accepting
a cancellation request, procedure termination, and full Evaluation cleanup are
distinct facts. Work whose termination is unknown keeps the request pending;
the controller never fabricates a successful cancellation to make the UI look
finished.

Status is a bounded projection of saved facts:

| Field | Meaning |
| --- | --- |
| `run_id`, `evaluation_version`, `deployment_id`, `profile`, `environment` | Original launch identity. |
| `controller.active` | Whether the private controller lock is currently held. It is not an Evaluation result. |
| `controller.last_started_at`, `last_stopped_at`, `last_error` | Most recent driver observations. A crash can leave no recorded stop time. |
| `cancel.requested_at`, `settled_at` | Durable cancellation intent and confirmed settlement. |
| `evaluation` | Saved allocation, admission, rejection, activity-end and seal times; procedure ID and report revision. It can be null after an interrupted allocation. |
| `procedure` | Last saved procedure `status` and `uncertainty`, or null before any observation. |

Status does not return RuntimeSettings, provider resolution, report rows or
authored outputs. Retrieve a requested saved report revision through
`evaluation_queries.evaluation_report`. Status cannot turn a process exit into
an overall Evaluation success state.

## Read saved measurement playback

Use the fixed Evaluation version, run ID and report revision. Obtain the
measurement ID from a saved report row or score row. On supported simulation
connections, Core reads the public events within that measurement's boundaries.

```python
from optpilot.evaluation_queries import evaluation_report
from optpilot.evaluation_simulation import evaluation_measurement_playback

report = evaluation_report(store, evaluation_version, run_id, revision=report_revision)
playback = evaluation_measurement_playback(
    store, evaluation_version, run_id,
    revision=report_revision, measurement_id=measurement_id,
)
```

The playback query verifies that the measurement belongs to the selected report
assignment and uses its saved system and connection. The event window begins
after the saved start position and ends at the saved end position. Incomplete
or unsupported measurements and windows over the API's bounds return an
unavailable status with a reason. The query starts no simulation. A compatible
viewer can separately play recorded model frames if the run captured them.
See [a concrete Desktop measurement](evidence.md#trace-a-desktop-score-to-a-measurement).

## Archive a saved report

Use the fixed Evaluation version, the sealed run ID and the completed report
revision to select the report. Preview lists the archive scope and payload
sizes. Export includes the original score, aggregate and error values, which
may contain private data.

```bash
optpilot evaluation bundle preview --store "$store" --evaluation-version "$version" --run-id "$run" --revision 1
optpilot evaluation bundle export report.zip --store "$store" --evaluation-version "$version" --run-id "$run" --revision 1 --include-private
optpilot evaluation bundle inspect report.zip
optpilot evaluation bundle show report.zip > result.json
```

`optpilot.evaluation_report_bundle` exposes the same `preview`, `export` and
`inspect` operations. Its `read` function returns the verified original rows
and result as UTF-8 bytes, along with the metadata and measurement summaries.
The archive format is `optpilot.evaluation-report-bundle.v1`. Inspection and
reading require only the archive file and Core.

The archive preserves the report's fixed version, run, revision, timestamps
and frozen rows digest. Its checksums verify archive integrity. Measurement
summaries describe the run as observed at export time. They include measurement
IDs, fixed candidate and task instance versions, status, boundaries and
timestamps. The archive records when the summary collection exceeds its limit.
It excludes calls, executions, system observations, raw measurement evidence,
journals, runtime and credential records, source files, and other revisions or
runs.

## Archive runtime evidence

```bash
optpilot evaluation runtime-bundle preview --store "$store" --evaluation-version "$version" --run-id "$run"
optpilot evaluation runtime-bundle export runtime.zip --store "$store" --evaluation-version "$version" --run-id "$run" --include-private
optpilot evaluation runtime-bundle inspect runtime.zip
optpilot evaluation runtime-bundle show runtime.zip > evidence.json
```

The runtime archive uses the `optpilot.evaluation-runtime-bundle.v1` format.
It preserves saved call snapshots, backend result values from executions owned
only by the selected run, and saved system messages linked to those calls or to
measurements on a system created for that run. Call evidence on a shared
system must be attributed to the selected call in its original Environment.
Inspection reports counts for shared executions and measurement links outside
these rules. The archive records when it captured these observations because
backend results can receive updates after the run seals.

`optpilot.evaluation_runtime_bundle` exposes `preview`, `export`, `inspect` and
`read`. Read returns the verified evidence, including the exact contents of
saved call snapshots, backend results and system messages as UTF-8 JSON text.
The text retains the original numeric representations. Export includes saved
business values and requires an explicit private data opt-in. The ZIP contains
only the manifest and evidence, with scope and size limits checked on read.
The ZIP limits each evidence collection to 4,096 records and the combined
evidence to 48 MiB. For a larger run, export to a new directory and use the
inventory to choose which evidence to read:

```bash
optpilot evaluation runtime-bundle preview --sharded --store "$store" --evaluation-version "$version" --run-id "$run"
optpilot evaluation runtime-bundle export runtime-shards --sharded --store "$store" --evaluation-version "$version" --run-id "$run" --include-private
optpilot evaluation runtime-bundle inspect runtime-shards
optpilot evaluation runtime-bundle show runtime-shards --shard 1 > context.json
```

Sharded export reads the run in one read-only snapshot and preserves the same
ownership rules and exact saved values. The inventory lists each shard by
number, kind, count, size and checksum. Both `inspect` and `show` verify the
whole directory before returning metadata or writing the requested shard.
Each shard holds at most 4,096 records and 48 MiB. The directory allows up to
512 shards and 512 MiB of evidence. The original sharded format keeps calls
and system records in shard 1. If they need pagination, the new format keeps
the omission counts in shard 1 and lists separate `calls`, `system_records`
and `executions` shards in the inventory. A saved report can also be exported
independently with `optpilot evaluation bundle export`.

## Restore an Evaluation archive

Pair the report and runtime bundles from the same sealed Evaluation run.
Each bundle retains its own observation time. The restored archive holds
the selected report revision, its measurement summaries and the saved runtime
evidence for offline reading. It preserves the exact source bundle files in a
private directory.

```bash
optpilot evaluation archive restore --report report.zip --runtime runtime.zip --destination saved-run
optpilot evaluation archive inspect saved-run
optpilot evaluation archive show saved-run --section report > result.json
optpilot evaluation archive show saved-run --section runtime > evidence.json
```

To restore a sharded runtime bundle, pass its directory as `--runtime`. Use
`inspect` to list shard numbers before reading a runtime shard:

```bash
optpilot evaluation archive restore --report report.zip --runtime runtime-shards --destination saved-run-sharded
optpilot evaluation archive inspect saved-run-sharded
optpilot evaluation archive show saved-run-sharded --section runtime --shard 1 > context.json
```

The `optpilot.evaluation_archive` API exposes `restore`, `inspect` and `read`.
Use `read(path, shard=number)` for a sharded runtime payload. The manifest
binds both bundles to the original run and records a checksum for every member.
Inspection verifies both bundles and reports their omitted evidence. The
restored directory can move independently of the source files. This archive
is for offline viewing of saved evidence. Resuming a run requires its original
ledger and configured runtime.

## Archive a sealed Evaluation ledger

Use the ledger archive when you need all saved report revisions, run records,
and their fixed definitions and resources in one SQLite file. The file contains
private values such as inputs, source files, provider observations and backend
receipts. Review the preview before exporting. A run must be sealed and have
unambiguous ownership of its systems, executions and evidence. This format
supports experiment schema 26 and bounds the archive at 512 MiB. For larger
runs, use the sharded runtime evidence export above.

```bash
optpilot evaluation ledger-archive preview --store "$store" --evaluation-version "$version" --run-id "$run"
optpilot evaluation ledger-archive export sealed.sqlite3 --store "$store" --evaluation-version "$version" --run-id "$run" --include-private
optpilot evaluation ledger-archive inspect sealed.sqlite3 --sha256 "$digest"
optpilot evaluation ledger-archive restore sealed.sqlite3 --sha256 "$digest" --destination recovered.sqlite3
optpilot evaluation ledger-archive report recovered.sqlite3 --sha256 "$digest" --revision 2
```

Set `digest` to the SHA-256 printed at export and retain it independently of the
file. Restore verifies the digest and SQLite contents before copying the file.
If you receive an archive from someone else, obtain the digest through a
trusted channel. The digest verifies the copy you received. Use the
`optpilot.evaluation_ledger_archive.open_read_only` context manager to query
other records offline. The archive marker prevents the live ledger writer from
opening the file for an Evaluation run.

For a closed shared Callback system with exactly two sealed Evaluation runs,
use the shared ledger archive and specify both fixed version and run pairs.
The system must have one confirmed terminated creator connection and one
confirmed disconnected peer, with matching Callback provider evidence and
unambiguous ownership of each execution. The archive preserves both histories
and their report revisions in the same read-only file.

```bash
optpilot evaluation shared-ledger-archive preview --store "$store" --run "$creator_version" "$creator_run" --run "$peer_version" "$peer_run"
optpilot evaluation shared-ledger-archive export shared.sqlite3 --store "$store" --run "$creator_version" "$creator_run" --run "$peer_version" "$peer_run" --include-private
optpilot evaluation shared-ledger-archive inspect shared.sqlite3 --sha256 "$digest"
optpilot evaluation shared-ledger-archive restore shared.sqlite3 --sha256 "$digest" --destination recovered-shared.sqlite3
optpilot evaluation shared-ledger-archive report recovered-shared.sqlite3 --sha256 "$digest" --run-id "$peer_run" --revision 2
```

## Procedure measurement status

In either local profile, a procedure can poll measurement status with
`get_measurement({"measurement_id": id, "view": "summary"})`. The reply contains
`measurement_id` and `status`, plus the persisted `start` and `end` boundaries
when present. Its size does not grow with the measurement's evidence history.
Omitting `view` returns the complete legacy measurement result, including the
record identifiers, execution use and issues. Both forms are subject to the
same procedure permission and measurement ownership checks.

The trusted local Procedure host bounds each run to 100,000 frames and
64 MiB of payload independently for requests and replies. The existing
per-frame limit also applies. Reply accounting includes the program start
and each durably queued delivery, including retransmissions.
