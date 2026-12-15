# Abstraction runtime ledger encoding v1

Status: selected PR-01 encoding promoted to active experiment migration 7 in PR-03; PR-06 appends migration 8 for request allocation and Candidate channels. A migration establishes storage shape; it does not establish implemented runtime behavior. The [approved article](../article.md), particularly sections 2, 6, 7, 9 and 11, defines the business contract; the [implementation plan](../implementation-plan.md) defines the delivery stages. Sections 1–6 retain the M2 baseline; section 7 records the bounded PR-06 additions and their internal proofs.

## 1. One store, explicit format boundary

Append migrations to `EXPERIMENT_SCHEMA` in `_active_schemas.py`; its published migrations 1–6 and `legacy_version=2` remain unchanged. Use `_experiment_store.database`, the existing `experiments.sqlite3`, WAL, foreign keys, `BEGIN IMMEDIATE` transactions, backups and checksum checks. Do not introduce a second Realm engine or reinterpret existing `runs`, `trials`, `reviews`, `generations`, or `query_trials`.

PR-02 remains responsible for the exact internal new-definition version record and directory persistence encoding. All `*_version` columns below reference the existing `versions(id)`. The storage API must additionally check the referenced record's explicit new-format marker and exact PascalCase kind. `RuntimeSettings` is frozen in the evaluation-run start record, not inserted as a ninth definition kind. `version_derivations` and `version_edges` remain reusable once PR-02 supplies their established metadata fields; do not make old `version_info()` parse a new payload as a legacy Task.

Reuse `blobs(id, bytes)` and the current `BlobRef` hash domain. Frozen large JSON inputs/messages are `canonical_json_bytes(value)` stored as ordinary blobs; they are not new definition versions. Directory resources follow the already selected `optpilot.directory.v1` encoding. A `*_blob` field references a blob containing exactly the named JSON value, with its digest checked on reads. Small `*_json` values are canonical JSON TEXT. SQL NULL means a field is absent; JSON `null` is the TEXT `null` or a blob containing those four bytes. Credentials remain references; do not persist resolved secrets in snapshots.

The selected M2 SQL encoding contains 17 tables, including shared-system records and immutable evidence inputs. Array-valued evidence links remain canonical arrays in their owning records; optional indexed projections can be added later and rebuilt. This avoids premature membership tables for every JSON array. Constraints requiring typed versions, JSON shapes, cross-row ownership, finite numbers, or status-transition rules belong in the same transactional ledger API, not only in a caller.

## 2. Identity scopes and authority

| Identity | SQL scope / binding | Persistence authority |
| --- | --- | --- |
| `evaluation_run_id` | Global primary key. Bound to one Evaluation version and one fixed RuntimeSettings value. | Evaluation execution service |
| `candidate_run_id` | Global primary key; fixed Evaluation, participant, Candidate version and Task version. | Evaluation execution service |
| Principal `run_id` / `program_run_id` | Global actor key. ProgramBinding, ValueBinding, background and prepare identities are distinct. A managed identity need not have a process/execution. | Execution service; actual program state comes from its backend |
| Core ServiceRequest `id` | `(program_run_id, id)`; immutable method and params. | Core request journal; SDK persists its caller ID across recovery |
| Candidate `submission_id` | `(actor_run_id, submission_id)`; binds measurement, decision, operation, raw value and reply handle. | Core calls table, before mapping or external submission |
| Candidate `service_id` | `(actor_run_id, service_id)` in a distinct request channel from procedure/generator requests. | Core request journal, M3 |
| Adapter method `id` | Global unique, generated and persisted before sending. Original Environment, method and params remain fixed. | Core outgoing journal plus Adapter's own durable dedup/recovery record |
| Adapter `call_id` | Global unique; distinct from method request ID and Candidate submission ID. | Core call identity; Adapter/system confirms execution and effects |
| `system_id` | Global stable actual-system identity, not an Evaluation child. | Actual system/Adapter, checked by the designated coordinator |
| `connection_id` | Stable logical session; fixed Environment, initial and event subscription. Explicit close/reopen gets a new ID. | Adapter's durable open result, recorded by Core |
| `sender_id` | Stable sending stream fixed to `(environment_version, system_id)`. | Coordinator registers from the actual connection, not claimed message data |
| Adapter `message_id` | Globally unique durable message identity; also unique `(sender_id, sequence)`. | Sender creates; record backend deduplicates and preserves first record |
| `record_id` / `position` | Global record ID; unique `(system_id, position)`. Different streams share one position order. | Designated system coordinator |
| `measurement_id` / `MeasurementRequest.submission_id` | Both global unique; original submission permanently binds its full request and owner. | Core measurement service |
| `score_id` | Global unique, one accepted score request and fixed ordered samples. | Core scoring service |
| Backend `submission_id` | Unique `(backend_id, submission_id)`; binds the exact native request. | Core/Environment Adapter persists submission; backend deduplicates and confirms |
| `backend_execution_id` | Scoped to stable `backend_id`, not a hostname or an Evaluation alias. | Backend; absent while acceptance is unconfirmed |
| `cost_id` | Globally unique immutable usage increment. Same ID/different contents is a conflict. | Meter authority reports; Core records/deduplicates |
| TrialRequest `submission_id` | Global unique; separate business type from measurement submissions. | Core generator trial service, M4 |

The same literal string in different typed namespaces is not automatically the same operation. Do not use a single untyped `submission_id` map for Candidate values, measurements, trial requests and backend submissions. A retry under an existing identity compares canonical content before returning the original object. Digests accelerate comparison; stored canonical content remains available for exact conflict diagnostics.

## 3. Executable M2 migration

The SQL block below is executable against experiment schema version 6 and is copied byte for byte to `tests/fixtures/definition-v1/ledger-v1.sql` and `EVALUATION_LEDGER_V1_SQL` in `src/optpilot/_evaluation_schema.py`. Keep all three copies identical; `tests/core/test_definition_ledger_contract.py` checks that equality and exercises the fixture against a version 6 temporary database. Core loads the production constant as migration 7, never the test fixture. Published migration SQL, including comments and whitespace, is immutable; subsequent changes require a new migration.

Foreign-key declaration order is irrelevant to SQLite. Resolve nullable back-links only after both rows exist; do not disable foreign-key enforcement to insert the execution graph. `CHECK(json_valid(...))`, uniqueness and foreign keys establish storage shape only. The transactional ledger API must enforce typed versions, ownership, replay/content comparison, write-once terminal results and valid transitions. The fixture tests do not establish those runtime guarantees. Explicit stage gating accepts only the M2 feature subset even though the ledger can retain richer records.

```sql
-- Experiment migration 7: selected abstraction ledger encoding v1.
-- Immutable SQL; keep the production constant, documented block and fixture identical.
CREATE TABLE evaluation_runs (
    id TEXT PRIMARY KEY,
    evaluation_version TEXT NOT NULL REFERENCES versions(id),
    runtime_json TEXT NOT NULL CHECK(json_valid(runtime_json)),
    resolution_json TEXT NOT NULL CHECK(json_valid(resolution_json)),
    allocated_at REAL NOT NULL,
    admitted_at REAL,
    launch_rejected_at REAL,
    activity_ended_at REAL,
    sealed_at REAL,
    procedure_run_id TEXT UNIQUE REFERENCES evaluation_actors(run_id),
    report_revision INTEGER NOT NULL DEFAULT 0 CHECK(report_revision >= 0),
    issues_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(issues_json))
);

CREATE TABLE evaluation_candidate_runs (
    id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    participant TEXT NOT NULL,
    candidate_version TEXT NOT NULL REFERENCES versions(id),
    task_version TEXT NOT NULL REFERENCES versions(id),
    created_at REAL NOT NULL,
    close_requested_at REAL,
    closed_at REAL
);
CREATE INDEX evaluation_candidate_runs_owner
    ON evaluation_candidate_runs(evaluation_run_id, participant, id);

CREATE TABLE evaluation_actors (
    run_id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    role TEXT NOT NULL CHECK(role IN ('procedure','candidate','generator','background')),
    managed INTEGER NOT NULL CHECK(managed IN (0,1)),
    participant TEXT,
    candidate_run_id TEXT REFERENCES evaluation_candidate_runs(id),
    binding TEXT,
    measurement_id TEXT REFERENCES evaluation_measurements(measurement_id),
    prepare_index INTEGER CHECK(prepare_index >= 0),
    definition_version TEXT NOT NULL REFERENCES versions(id),
    definition_pointer TEXT NOT NULL,
    options_json TEXT CHECK(options_json IS NULL OR json_valid(options_json)),
    resolution_json TEXT NOT NULL CHECK(json_valid(resolution_json)),
    admitted_at REAL NOT NULL,
    activity_ended_at REAL,
    state_json TEXT CHECK(state_json IS NULL OR json_valid(state_json)),
    finished_candidates_json TEXT
        CHECK(finished_candidates_json IS NULL OR json_valid(finished_candidates_json))
);
CREATE UNIQUE INDEX evaluation_actors_binding
    ON evaluation_actors(candidate_run_id,binding)
    WHERE candidate_run_id IS NOT NULL;
CREATE UNIQUE INDEX evaluation_actors_preparation
    ON evaluation_actors(measurement_id,prepare_index)
    WHERE prepare_index IS NOT NULL;
CREATE INDEX evaluation_actors_owner ON evaluation_actors(evaluation_run_id,run_id);

CREATE TABLE evaluation_requests (
    journal_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL CHECK(channel IN ('service','adapter','candidate_service')),
    scope_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    evaluation_run_id TEXT REFERENCES evaluation_runs(id),
    actor_run_id TEXT REFERENCES evaluation_actors(run_id),
    environment_version TEXT REFERENCES versions(id),
    connection_id TEXT REFERENCES evaluation_connections(connection_id),
    parent_journal_id TEXT REFERENCES evaluation_requests(journal_id),
    step_key TEXT,
    method TEXT NOT NULL,
    params_blob TEXT NOT NULL REFERENCES blobs(id),
    content_digest TEXT NOT NULL,
    progress_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(progress_json)),
    unconfirmed_json TEXT CHECK(unconfirmed_json IS NULL OR json_valid(unconfirmed_json)),
    terminal_json TEXT CHECK(terminal_json IS NULL OR json_valid(terminal_json)),
    accepted_at REAL NOT NULL,
    terminal_at REAL,
    UNIQUE(channel,scope_id,request_id),
    UNIQUE(parent_journal_id,step_key),
    CHECK((terminal_json IS NULL) = (terminal_at IS NULL)),
    CHECK(channel <> 'adapter' OR scope_id = '')
);
CREATE UNIQUE INDEX evaluation_requests_adapter_identity
    ON evaluation_requests(request_id) WHERE channel='adapter';
CREATE INDEX evaluation_requests_owner
    ON evaluation_requests(evaluation_run_id,accepted_at,journal_id);

CREATE TABLE evaluation_systems (
    system_id TEXT PRIMARY KEY,
    coordinator_id TEXT NOT NULL,
    clock_mode TEXT NOT NULL CHECK(clock_mode IN ('external','autonomous')),
    last_position INTEGER NOT NULL DEFAULT 0 CHECK(last_position >= 0),
    boundary_json TEXT NOT NULL CHECK(json_valid(boundary_json)),
    first_seen_at REAL NOT NULL
);

CREATE TABLE evaluation_connections (
    connection_id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    environment_version TEXT NOT NULL REFERENCES versions(id),
    system_id TEXT NOT NULL REFERENCES evaluation_systems(system_id),
    open_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    initial_blob TEXT NOT NULL REFERENCES blobs(id),
    events_json TEXT NOT NULL CHECK(json_valid(events_json)),
    adapter_description_json TEXT NOT NULL CHECK(json_valid(adapter_description_json)),
    resolution_json TEXT NOT NULL CHECK(json_valid(resolution_json)),
    session_json TEXT NOT NULL CHECK(json_valid(session_json)),
    poll_cursor TEXT,
    opened_at REAL NOT NULL,
    disconnected_at REAL,
    termination_confirmed_at REAL
);
CREATE INDEX evaluation_connections_system
    ON evaluation_connections(system_id,environment_version,connection_id);

CREATE TABLE evaluation_message_streams (
    sender_id TEXT PRIMARY KEY,
    environment_version TEXT NOT NULL REFERENCES versions(id),
    system_id TEXT NOT NULL REFERENCES evaluation_systems(system_id),
    registration_connection_id TEXT NOT NULL REFERENCES evaluation_connections(connection_id),
    last_processed_sequence INTEGER NOT NULL DEFAULT 0 CHECK(last_processed_sequence >= 0),
    registered_at REAL NOT NULL
);

CREATE TABLE evaluation_message_records (
    record_id TEXT PRIMARY KEY,
    system_id TEXT NOT NULL REFERENCES evaluation_systems(system_id),
    position INTEGER NOT NULL CHECK(position > 0),
    wall_time REAL NOT NULL,
    message_id TEXT NOT NULL UNIQUE,
    sender_id TEXT NOT NULL REFERENCES evaluation_message_streams(sender_id),
    sequence INTEGER NOT NULL CHECK(sequence > 0),
    envelope_blob TEXT NOT NULL REFERENCES blobs(id),
    payload_type TEXT NOT NULL,
    call_id TEXT,
    request_id TEXT,
    UNIQUE(system_id,position),
    UNIQUE(sender_id,sequence)
);
CREATE INDEX evaluation_message_records_stream
    ON evaluation_message_records(sender_id,sequence);
CREATE INDEX evaluation_message_records_call
    ON evaluation_message_records(call_id,system_id,position);

CREATE TABLE evaluation_measurements (
    measurement_id TEXT PRIMARY KEY,
    submission_id TEXT NOT NULL UNIQUE,
    submission_blob TEXT NOT NULL REFERENCES blobs(id),
    submission_digest TEXT NOT NULL,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    participant TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK(purpose IN ('trial','final','auxiliary')),
    trial_submission_id TEXT,
    task_instance_version TEXT NOT NULL REFERENCES versions(id),
    candidate_version TEXT NOT NULL REFERENCES versions(id),
    candidate_run_id TEXT NOT NULL REFERENCES evaluation_candidate_runs(id),
    connection_id TEXT NOT NULL REFERENCES evaluation_connections(connection_id),
    status TEXT NOT NULL CHECK(status IN
        ('preparing','running','closing','completed','failed','cancelled','unsupported')),
    start_json TEXT CHECK(start_json IS NULL OR json_valid(start_json)),
    end_json TEXT CHECK(end_json IS NULL OR json_valid(end_json)),
    closing_reason TEXT,
    context_computation_id TEXT REFERENCES evaluation_computations(computation_id),
    condition_records_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(condition_records_json)),
    record_ids_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(record_ids_json)),
    execution_use_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(execution_use_json)),
    issues_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(issues_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    CHECK(end_json IS NULL OR start_json IS NOT NULL)
);
CREATE INDEX evaluation_measurements_report_row
    ON evaluation_measurements(evaluation_run_id,participant,task_instance_version,purpose,measurement_id);
CREATE INDEX evaluation_measurements_connection
    ON evaluation_measurements(connection_id,status,measurement_id);

CREATE TABLE evaluation_control_assignments (
    assignment_id TEXT PRIMARY KEY,
    measurement_id TEXT NOT NULL REFERENCES evaluation_measurements(measurement_id),
    source_key TEXT NOT NULL,
    actor_run_id TEXT NOT NULL REFERENCES evaluation_actors(run_id),
    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0),
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    control_blob TEXT NOT NULL REFERENCES blobs(id),
    granted_scope_json TEXT NOT NULL CHECK(json_valid(granted_scope_json)),
    confirmed_boundary_json TEXT CHECK(confirmed_boundary_json IS NULL OR json_valid(confirmed_boundary_json)),
    pending_journal_id TEXT REFERENCES evaluation_requests(journal_id),
    UNIQUE(measurement_id,source_key)
);

CREATE TABLE evaluation_calls (
    call_id TEXT PRIMARY KEY,
    actor_run_id TEXT NOT NULL REFERENCES evaluation_actors(run_id),
    submission_id TEXT NOT NULL,
    submission_blob TEXT NOT NULL REFERENCES blobs(id),
    submission_digest TEXT NOT NULL,
    measurement_id TEXT NOT NULL REFERENCES evaluation_measurements(measurement_id),
    assignment_id TEXT NOT NULL REFERENCES evaluation_control_assignments(assignment_id),
    assignment_revision INTEGER NOT NULL CHECK(assignment_revision >= 0),
    operation TEXT NOT NULL,
    principal_json TEXT NOT NULL CHECK(json_valid(principal_json)),
    request_id TEXT,
    arguments_blob TEXT REFERENCES blobs(id),
    state_json TEXT NOT NULL CHECK(json_valid(state_json)),
    record_ids_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(record_ids_json)),
    execution_ids_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(execution_ids_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(actor_run_id,submission_id)
);
CREATE INDEX evaluation_calls_measurement ON evaluation_calls(measurement_id,call_id);

CREATE TABLE evaluation_computations (
    computation_id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    purpose TEXT NOT NULL,
    owner_version TEXT NOT NULL REFERENCES versions(id),
    function_pointer TEXT NOT NULL,
    cause_journal_id TEXT REFERENCES evaluation_requests(journal_id),
    cause_key TEXT NOT NULL,
    input_blob TEXT NOT NULL REFERENCES blobs(id),
    resolution_json TEXT NOT NULL CHECK(json_valid(resolution_json)),
    attempts_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(attempts_json)),
    output_blob TEXT REFERENCES blobs(id),
    error_json TEXT CHECK(error_json IS NULL OR json_valid(error_json)),
    finished_at REAL,
    UNIQUE(evaluation_run_id,cause_key)
);

CREATE TABLE evaluation_scores (
    score_id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    service_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    accepted_order INTEGER NOT NULL CHECK(accepted_order > 0),
    task_instance_version TEXT NOT NULL REFERENCES versions(id),
    candidate_version TEXT NOT NULL REFERENCES versions(id),
    measurement_ids_json TEXT NOT NULL CHECK(json_valid(measurement_ids_json)),
    frozen_input_blob TEXT NOT NULL REFERENCES blobs(id),
    computation_id TEXT UNIQUE REFERENCES evaluation_computations(computation_id),
    report_participant TEXT,
    superseded_by_score_id TEXT REFERENCES evaluation_scores(score_id),
    result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
    accepted_at REAL NOT NULL,
    finished_at REAL,
    UNIQUE(evaluation_run_id,accepted_order),
    CHECK((result_json IS NULL) = (finished_at IS NULL))
);
CREATE INDEX evaluation_scores_current
    ON evaluation_scores(evaluation_run_id,report_participant,task_instance_version,superseded_by_score_id,accepted_order);

CREATE TABLE evaluation_executions (
    execution_id TEXT PRIMARY KEY,
    backend_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    backend_execution_id TEXT,
    backend_binding_json TEXT NOT NULL CHECK(json_valid(backend_binding_json)),
    backend_description_json TEXT NOT NULL CHECK(json_valid(backend_description_json)),
    input_blob TEXT NOT NULL REFERENCES blobs(id),
    prepared_json TEXT NOT NULL CHECK(json_valid(prepared_json)),
    request_blob TEXT NOT NULL REFERENCES blobs(id),
    request_digest TEXT NOT NULL,
    versions_json TEXT NOT NULL CHECK(json_valid(versions_json)),
    state_json TEXT NOT NULL CHECK(json_valid(state_json)),
    result_json TEXT NOT NULL CHECK(json_valid(result_json)),
    links_json TEXT NOT NULL CHECK(json_valid(links_json)),
    cause_journal_id TEXT REFERENCES evaluation_requests(journal_id),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(backend_id,submission_id)
);
CREATE INDEX evaluation_executions_native
    ON evaluation_executions(backend_id,backend_execution_id);

CREATE TABLE evaluation_usage (
    cost_id TEXT PRIMARY KEY,
    usage_json TEXT NOT NULL CHECK(json_valid(usage_json)),
    content_digest TEXT NOT NULL,
    first_reporting_execution_id TEXT NOT NULL REFERENCES evaluation_executions(execution_id),
    recorded_at REAL NOT NULL
);

CREATE TABLE evaluation_reports (
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    revision INTEGER NOT NULL CHECK(revision > 0),
    rows_blob TEXT NOT NULL REFERENCES blobs(id),
    rows_digest TEXT NOT NULL,
    aggregate_computation_id TEXT UNIQUE REFERENCES evaluation_computations(computation_id),
    result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
    triggered_at REAL NOT NULL,
    finished_at REAL,
    PRIMARY KEY(evaluation_run_id,revision),
    CHECK((result_json IS NULL) = (finished_at IS NULL))
);

CREATE TABLE evaluation_evidence_issues (
    issue_id TEXT PRIMARY KEY,
    system_id TEXT REFERENCES evaluation_systems(system_id),
    sender_id TEXT REFERENCES evaluation_message_streams(sender_id),
    evaluation_run_id TEXT REFERENCES evaluation_runs(id),
    kind TEXT NOT NULL,
    evidence_blob TEXT NOT NULL REFERENCES blobs(id),
    recorded_at REAL NOT NULL
);
CREATE INDEX evaluation_evidence_issues_system
    ON evaluation_evidence_issues(system_id,recorded_at,issue_id);
```

### Owners, stored values and transaction rules

| Tables | Single persistence owner | Important invariants |
| --- | --- | --- |
| `evaluation_runs`, `evaluation_candidate_runs`, `evaluation_actors` | Evaluation service | Frozen start inputs and ownership; no generated process for managed ValueBinding. Reopening a logical actor keeps its original identity. Runtime capability resolution is persisted separately from declared dependencies. |
| `evaluation_requests` | Core protocol dispatcher/outgoing Adapter dispatcher | A terminal result is written once, including a terminal rejection or failure. `unconfirmed` is mutable reconciliation information, never the terminal cache. `progress_json` contains internal steps and their already allocated identities, not an independent workflow language. |
| `evaluation_systems`, `evaluation_control_assignments` | Designated system coordinator | Atomic revision/active-state changes, one system order. Pending revocation does not set `active=false` or seal a measurement. The Adapter/system must confirm the external control boundary. |
| `evaluation_connections`, `evaluation_message_streams`, `evaluation_message_records`, `evaluation_evidence_issues` | Coordinator/record ingest service | Verify connection-derived stream attribution. Commit the canonical message, its first position/time and ingestion cursor atomically. Preserve conflicts and gaps as evidence without admitting conflicting messages. |
| `evaluation_measurements`, `evaluation_calls` | Measurement/call service, under coordinator authorization | Original identities, values and principals survive failure. Initial internal rejection still has a call ID. Request history and call state are different facts. |
| `evaluation_computations`, `evaluation_scores` | Function runner/scoring service | Frozen authorized inputs, function location/version, actual resource resolution and diagnostic attempts; terminal result immutable. Score admission and current-set replacement are atomic. |
| `evaluation_executions`, `evaluation_usage` | Backend integration/usage recorder | Stable backend submission identity before effects; physical state/result availability separate. Usage increments deduplicate globally. No synthetic success from process exit. |
| `evaluation_reports` | Report builder | Freeze all rows together; aggregate takes only those rows. Persist snapshots in trigger order, never overwrite history. |

`definition_pointer` and `function_pointer` are JSON Pointers into the frozen definition envelope, such as `/spec/procedure`, `/spec/implementations/0/bindings/policy`, `/spec/score/compute` or `/spec/permissions`. They avoid inventing separately saved FunctionRef objects. Validate that the selected version and pointer produce the expected type before persistence.

`evaluation_measurements` obtains immutable `system_id` and Environment through `connection_id`, and exposes them in the public measurement record by a join. `evaluation_calls` obtains system/Environment through measurement/connection. Do not store independent mutable copies of these bindings. Materialized query columns added later must be marked rebuildable projections.

`evaluation_actors.state_json` stores ProgramState only for real programs. Backend execution state remains authoritative; this is a transactionally maintained query snapshot, or can be computed on read. `finished_candidates_json` is authoritative and distinct from execution state: SQL NULL means no successful finish; `[]` means successful empty finish. It is only populated in M4.

`evaluation_executions` is inserted only after `PreparedExecution.ready=true`, with the exact native request and digest present, and before calling submit. Pending, rejected and not-ready preparation belongs in its owning request journal with the original input, checks, estimates and issues. A failed preparation creates no submitted execution row or invented BackendStatus. Ready preparation and the newly allocated execution/submission identity are committed together before any external effect. The execution can initially have BackendStatus `submitted`, uncertainty true, and no backend_execution_id; these facts must not claim that the backend accepted it.

For raw messages, `payload_type`, `call_id` and `request_id` are immutable query projections extracted from the envelope. Nested call_status uses `payload.snapshot.call_id`. Core-generated rejected-call evidence must follow the same controlled sender registration if represented as MessageRecord; it must not impersonate an Adapter. The original raw Candidate submission remains separately preserved even if mapping never yields arguments.

## 4. Required atomic algorithms

### A. Accepting service requests and restoring steps

Insert `(channel='service', scope_id=actor_run_id, request_id=id)` with method/params before handling. Existing identical identity/content returns the existing journal's terminal result or attaches to its pending work. A content conflict records an issue and returns `identity_conflict`, without replacing the original record. Persist each outgoing Adapter ID and its stable `step_key` under the parent journal before send. Recovery looks up that step; it does not generate a second open/advance/submit ID.

The process may fail between external effect and local result persistence. The resumed journal remains pending/unconfirmed and queries the same Adapter request. No local SQL transaction can itself prove that physical execution did not happen. The Adapter must keep its own durable request/native-command journal; Core's journal is evidence and recovery coordination, not a replacement for that authority.

An `outcome:ok` submit_call result can contain `CallSnapshot.status:accepted`. Freeze that method return. Subsequent call_result / a fresh inspect_call request updates `evaluation_calls.state_json`; it never changes the original submit_call terminal JSON. Similarly a frozen submit_trial response can say accepted even after a new query says succeeded. Only `unconfirmed` method observations can evolve under the original request identity until a terminal method outcome is saved.

### B. Allocating record positions and detecting replay

For a received envelope, first verify the stream's registered Environment/system and compare any existing `message_id` and `(sender_id,sequence)` rows. An identical replay returns the original record_id, position and wall_time without incrementing a counter. Conflicting content/sequence is recorded as an issue, not overwritten. Different identities with byte-identical payloads remain distinct records.

Within the designated coordinator's `BEGIN IMMEDIATE` transaction, process the stream's confirmed sequence order, allocate `position=last_position+1` for its system, insert the message record and advance the system counter. Other streams use the same counter. Sequence is a per-stream transport order; position is the system's evidence-availability order; neither is a timestamp or a business sampling ID. A confirmed gap is persisted with the relevant stream/sequence/boundary evidence; do not fabricate rows for missing sequence numbers. Backend poll cursor advancement and committed ingestion must be recoverable together, so a crash replays rather than silently skipping an uncommitted batch.

M2 uses one designated coordinator in this same store. M5 external coordinator deployments must preserve the coordinator's authoritative positions when importing/replicating; a second store must not renumber those records.

### C. Measurement and managed fixed-value submission

On successful `start_candidate`, persist the candidate run and one managed actor for each ValueBinding before returning the candidate_run_id. `evaluation_candidate_runs.created_at` is the successful admission time, not an earlier allocation time; the binding actors record that same admitted_at. The first accepted start_candidate or start_generator determines the participant start, including a fixed-value Candidate whose first measurement happens later. Repeated measurements reuse these binding actors and their run_id; starting a new candidate run creates new actors.

Accept MeasurementRequest once by global submission_id and bind its exact original request. Reference the previously started candidate run and binding actors, then allocate only the measurement and its control assignment records before preparation. Once required background checks and acquisition are confirmed, write start; then freeze and compute Task.context. Only successful context opens bindings and creates each managed on_start submission. That submission has the same stable actor-scoped identity/content rules as CandidateOutput.submit_value. A failed context leaves start, records failure and proceeds through confirmed revocation to end; it creates no on_start effect.

Persist a call row and the original value before mapping/permissions. Save each function's authorized fixed input/result and bind the resulting arguments once. A validation/mapping rejection becomes a rejected call; it is not sent to the Adapter. A valid submission references the exact assignment revision and the preallocated Adapter request. Closing stops new submissions first, then reconciles revocation; only confirmed revocation permits end and the terminal measurement status. Accepted calls, result acquisition and physical effects continue to update under their original identities afterward.

| Current internal API | Durable effect |
| --- | --- |
| `admit_value_submission` | Fix the actor-scoped submission, principal and captured control revision. The first submission consumes this actor/measurement's `on_start` cause, including when it is rejected. |
| `bind_call_arguments` | Bind the original value directly, or the recorded output of the exact Task decision's map computation. Preserve invalid returned arguments; a failed map has no arguments. |
| `prepare_call_submission` | Check the fixed scope and permissions computations, then atomically save a Core-origin MessageRecord, an outgoing `submit_call` request and its protected `call_submission` receipt. |
| `reconcile_call_request` | Apply a saved `submit_call`, `inspect_call` or `cancel_call` observation. The protected `call_reconciliation` receipt deduplicates observations, including unconfirmed followed by a terminal method response. |
| `reconcile_call_records` | Associate actual records in system position order and merge their call facts. Progress and linked events preserve evidence without implying completion. |
| `link_call_executions` | Link existing executions that already identify this call; their physical state remains separate. |

The Core-origin sender has its own registered stream, separate from the Adapter outbox. Its message records local submission intent. An Adapter echo of the same envelope uses the original record identity and position. Exact submission retries recover their original call after closing; new submissions must pass the current control fence. The M2 admission API supports managed, proactive `ValueBinding` invocations with `when: "on_start"`. PR-06 adds the direct ProgramBinding/request path described in section 7; background submissions remain deferred.

Terminal call states and acquired result values are retained when contradictory evidence arrives, with an issue linking the conflict. An invalid business result remains in its raw evidence and marks acquisition incomplete when no valid value has been acquired. A successful `call_result` confirms acceptance and execution; uncertainty about physical effects remains until supported by later evidence. Method request order and raw message order describe different channels. A delayed response cannot clear newer unresolved facts merely because it was applied later; a query accepted after the relevant raw evidence can reconcile them.

Boundary start/end belong to the same system. `start_json`/`end_json` are each write-once. First closing reason is retained; mandated failure during closing can override the terminal status to failed while retaining earlier reasons in issues. A terminal measurement's actual outcome is not rewritten by a later successful score or late call result.

### D. Score input freezing and report replacement

Score admission validates that ordered, nonduplicate measurements are terminal with both boundaries and have one Candidate/TaskInstance. In one transaction allocate score_id and accepted_order, fix each sample's read_at, and persist the exact compute input `{"samples": [FunctionInput, ...]}` (sources, source-results, FunctionContext and referenced record IDs). `evaluation_scores.frozen_input_blob` and the eventual `evaluation_computations.input_blob` reference this same blob, not two independently editable inputs. Record gaps and authorized resource resolutions with that frozen input. `read_at` is per sample/system, never a single cross-system position. `window:measurement` still selects through the sealed end; `window:system` may include evidence available at this score's later read_at.

Before compute, mark eligible current older scores with intersecting measurement_ids as superseded by the new score. Eligibility is all-final measurements from one Evaluation/participant/TaskInstance. Never split an older joint score. A small M2 query can find overlap with `json_each(measurement_ids_json)` under the transaction; a future derived membership index may optimize it. Superseded rows do not reenter the current set when a newer score fails or an older computation finishes late.

Keep the frozen input even when a source error means compute is not invoked: computation_id can be NULL, and ScoreResult is incomplete. Failed compute produces failed; data gaps passed to a successful function retain incomplete. Persist ScoreResult once and bind it to the original service request's frozen terminal result. Same service ID resumes this exact score/read_at/input; new service ID creates a new score and may see late evidence.

When row content changes, freeze the complete ReportRow array and allocate a report revision under the same consistent ledger snapshot. Store pending aggregation as that revision, then fill its immutable final result. UI reads the latest completed saved revision; completion of an older aggregate cannot replace a newer revision. `report_revision` is the latest triggered revision, not permission to expose a partially assembled ReportResult. Unchanged rows reuse the saved report, including an aggregate failure, without recomputing on UI refresh. No report operation initiates measurement or score.

## 5. M2 versus later migrations

M2 requires the table set above for procedure, create/open recovery, a single independent system, ValueBinding on_start, initial background condition checks, context/maps/permissions, control revocation, actual Backend execution/use, raw call evidence, frozen Score and saved reports. It must accept only the implementation plan's bounded subset: empty prepare, no BackgroundProgram/Reward/Stop, and budget.limits empty. M2 accepts only ConditionChecks without a schedule; a scheduled ConditionCheck is rejected as unsupported before starting programs, opening systems or producing other side effects. Its mandatory initial check must never silently replace requested later checks. Scheduled checks and their durable cursors remain M3 work. Persisting a schema-valid richer object is not advertising execution support.

Migration 8 supplies the request, reply-handle and Candidate-channel tables described in section 7. Migration 9 adds `evaluation_trial_submissions`. Its global `submission_id` binds the Evaluation, Generator actor and participant, Candidate and Task Instance versions, canonical request, and original SDK request journal. The ledger binds the authenticated SDK request to its exact Evaluation permissions computation. Admission, the consumed `trial_count` unit and the terminal SDK reply commit together. The accepted row supplies the count for both Evaluation and participant limits. Queries read the submitting actor's current `TrialResult`; retrying the original SDK request returns its frozen reply. Migration 10 adds `evaluation_trial_completions` and `evaluation_trial_feedback_attempts`. The first accepted completion fixes the completion request and a feedback input drawn from the linked measurements, their original records and confirmed ScoreResults. A failed feedback may be retried under a new `complete_trial` request ID against the same input. Completed feedback stays in the current TrialResult and each SDK ID retains its own result. The rows below describe deferred work.

| Later stage | Necessary additional durable state | Deferred keys/columns; no parallel ledger |
| --- | --- | --- |
| M3 scheduled computations | Extend computation causes, not a new engine | Persist trigger/source boundary and decision in immutable input/cause_key; per-calculation acknowledged boundary retained in small `evaluation_schedule_cursors` table keyed `(measurement_id,definition_pointer,decision)` with last_boundary_json and pending_computation_id. Serial processing, same boundary trigger coalescing, separate final-at-end computation. |
| M4 publish/finish/select | `evaluation_candidate_provenance` | PK `(evaluation_run_id,participant,candidate_version,relation,source_id)` with relation published/finished/selected and evidence_blob; selection_record_id unique where selected. Finished list remains write-once on actor. Direct registered Candidate ownership comes from the Evaluation version; do not synthesize a publish. |
| M4/M5 enforced budgets | `evaluation_budget_reservations` and `evaluation_usage_allocations` | Reservation PK reservation_id, owner execution/request, scope `(evaluation_run_id,participant nullable)`, meter, enforcement, amount or deadline, state, source estimate blob; UNIQUE stable reservation key. Usage allocation PK `(cost_id,evaluation_run_id,participant)`, allocation_function version/pointer, amount, input_blob. Global cost record stays in evaluation_usage exactly once; wall-time uses admitted/actual-end facts, not summed execution durations. |
| M5 sharing/other backends | Coordinator connection/replication metadata only when actual deployment protocol is chosen | Do not add evaluation_id to system keys, duplicate messages per Evaluation, or make SQLite locks claim cross-host control. Preserve authoritative coordinator identity/revisions/positions. |

For execution budgets, missing or unknown backend acceptance retains reservations until reconciliation. Budget-specific columns are unnecessary for M2's explicitly empty limits, but execution preparation, actual usage and actor/Evaluation start facts are already preserved so subsequent budget implementation does not need to invent historical evidence.

## 6. Bounded M2 launch and genuine remaining gaps

### Fixed encoding decisions

**Launch handle.** The trusted local M2 launcher allocates a globally unique evaluation_run_id and exposes/persists that handle for its caller before launching any program or opening a system. It writes the exact Evaluation version and RuntimeSettings into an `evaluation_runs` row with `allocated_at` set and `admitted_at` NULL. Successful startup checks atomically set admitted_at; that timestamp, not allocation time, starts Evaluation wall-time accounting. Rejection records launch_rejected_at and issues, with no admission or effects. Continuation of this known local launch record retains its input and identity. Reinvoking the public `start_evaluation(evaluation,runtime)` without that local handle means a new launch; equal inputs are never treated as the same run. This is an implementation staging record, not a new field in the article's Evaluation/RuntimeSettings or a claim of a remote retry/idempotency API. M2 must expose the handle through its local launch/inspection path before doing dependent work; if a client never receives or persists it, the implementation must not promise that an unqualified retry finds the old run.

**Execution preparation.** Only ready preparation creates an execution row, with nonnull request_blob/request_digest. Pending/not-ready prepare evidence remains in the request journal. No new execution status is invented.

**System message identity.** Adapter MessageEnvelope.message_id is global in this encoding, implementing the article's unconditional same-message_id content-conflict rule (article lines 1029–1031), alongside the separately required `(sender_id,sequence)` constraint. Native IDs that are only locally unique must be translated to stable globally unique envelope IDs before ingest, while preserving the native identity in evidence. Candidate-channel message IDs remain explicitly actor-and-direction scoped, as article line 1396 specifies. Do not deduplicate by payload hash: two equal payloads can represent different messages.

### Genuine remaining gaps / deployment limits

1. **Cross-store shared-system authority is not defined by current storage code.** The article requires one coordinator per system but the active database is per project/store. M2 requires one local ledger/coordinator. M5 needs a deployment protocol for authoritative coordinator discovery, authentication, fencing and replication. Never accept two stores as independent position/control authorities for the same system. SQL alone does not solve this.
2. **Remote/unqualified top-level launch retry identity is unspecified.** The local preallocated handle above bounds M2; the article's public launch signature provides no caller request token. A future remote launch contract must specify identity/scope and recovery before promising exactly-once launch after a lost initial response. Content hashing is not an idempotency key because equal Evaluation/runtime inputs can intentionally launch independent runs.
3. **Record-gap wire detail is not fully specified.** poll returns only gap:boolean plus cursor/boundary; the backend may not know exact lost sequence ranges. `evaluation_evidence_issues.evidence_blob` must preserve exactly what is known (connection, poll request/result, before/after bounds, affected stream if known). Do not claim an exact missing range when the Adapter only confirms an unlocalized gap. Scores must freeze their conservative completeness decision.
4. **External native execution identity collisions need reconciliation, not invented uniqueness.** The article guarantees stable submission identity per backend, not that every backend can never report one native execution through multiple submissions. Enforce `(backend_id,submission_id)` and index native IDs; if duplicate native IDs arise, record/verify the relation instead of creating extra physical evidence or charging twice. A stricter adapter capability can impose further uniqueness.
5. **No authoritative evaluation-run status enum was specified.** This encoding stores allocation/admission/rejection/seal facts, procedure ProgramState and outstanding records. Any new public overall status enum must be defined separately; do not borrow old run/Trial enums and infer physical completion from procedure exit.

Migration 7 promotes the selected encoding without changing published migrations 1–6. Before PR-03 is merged, test migration checksum/rollback/newer-version rejection, transactional content-conflict handling, replay preserving first position/time, immutable method returns versus advancing call state, score frozen read_at and supersession, and shared-system evidence referenced by multiple Evaluations. The SQL fixture proves construction, representative structural keys/references and transaction rollback only; it does not implement or certify those runtime behaviors.

## 7. Bounded PR-06 request and Candidate-channel evidence

Migration 8 is `EVALUATION_INTERACTION_SQL` in `_active_schemas.py`. It appends three tables without changing migrations 1–7 or the migration-7 SQL block/fixture above. `test_evaluation_interaction_migration.py` checks the published SQL digests and the new storage constraints. These tables and the protected receipts below are internal ledger encodings; they add no fields to the accepted definition schemas, FunctionInput, CandidateInput/Output or Adapter wire protocol.

| Active table | Identity and stored facts | Transactional authority / checks |
| --- | --- | --- |
| `evaluation_system_requests` | PK `(system_id,request_id)`; fixed Environment, operation and unique `original_record_id`; state/reason, revision and target. | `_evaluation_system_requests.py` preserves the original raw request and derives eligible recipients from actual measurements, actors and control. Replays do not reopen closed requests. The original MessageRecord fixes each newly assigned recipient's initial observation cut, including when the recipient measurement starts later. |
| `evaluation_reply_handles` | PK opaque handle; unique `(system_id,request_id,request_revision)` and one unrevoked handle per request; exact measurement/actor/decision and assignment revision; issued/revoked times. | Assignment binds current authority before delivery. Revocation fences new replies; historical lookup retains the original request for recovery. A replacement cannot bypass still-active or pending prior control. |
| `evaluation_program_messages` | PK `(actor_run_id,direction,message_id)`; unique `(actor_run_id,direction,sequence)`; frozen envelope and first-recorded time. | `_evaluation_program_messages.py` validates the actual actor/channel and immutable content. New outbound messages pass current delivery authorization; exact existing messages retain their original IDs and sequence. Raw system records and internal proof fields are not Candidate envelopes. |

| Internal evidence location / owner | Fixed proof and recovery rule | Focused checks in `tests/core/` |
| --- | --- | --- |
| `evaluation_requests.progress_json.system_request_assignment` / request allocator | Original procedure assignment journal binds its allocation result and opaque handle; replay recovers the saved result after later request closure. | `test_evaluation_system_requests.py` |
| `call_reconciliation.observations` and `call_record_observations.observations` in protected request progress / call reconciler | Each exact method-response digest or original record ID retains its before/after call snapshot, validity/issues and actual application boundary. Raw-record observations live on the original submit-call journal. The application cut uses then-known Core position and application wall time, with unknown current system time; it does not backdate merged facts to the trigger's raw record. Missing historical receipts are not reconstructed from latest call state. | `test_evaluation_call_updates.py`; `test_evaluation_projections.py` |
| `evaluation_computations.cause_key`, input/output blobs and the outbound message / projection service | Canonical `optpilot.projection-cause.v1` fixes actor, measurement, decision, assignment revision, original trigger, input digest, evidence, read_at and delivery ID. Purposes are `decision_observe` and `decision_response`; no projection table is added. Missing Sources are frozen before execution; failed calculations retain their raw evidence without leaking private errors into Candidate messages or changing CallStatus. New delivery rechecks recipient authority. | `test_evaluation_projections.py`; `test_evaluation_computations.py` |
| `evaluation_requests.progress_json.system_advance` / `confirm_callback_advance` | `optpilot.callback-advance-receipt.v1` binds the original successful advance, provider/deployment, designated coordinator and exact committed same-connection poll. The original advance Boundary must match that ingestion's position and wall_time, with a verified gap-free complete provider prefix, including an empty poll when applicable. The reported system clock remains on the original receipt. Replay retains the original poll, cut and confirmation time. | `test_evaluation_advances.py`; `test_batch_coordinator.py` |
| Inbound program messages plus execution result / Candidate execution manager | Before publishing a settled result from a confirmed terminal Candidate execution, drain its bounded output into Core through an empty page. Each message commits independently; an interrupted drain resumes at the saved actor-channel sequence and leaves result acquisition pending. An available result racing an earlier nonterminal state cannot bypass this barrier. | `test_candidate_execution.py` |
| `evaluation_requests.progress_json.candidate_service` / Candidate service gateway | Bind the authenticated inbound envelope, frozen service implementation and permission backend, exact permissions computation, original Adapter child, outbound reply and resume range. A pre-dispatch cancellation atomically stores its call snapshot and permission-proven application cut. New query/cancel/resume services require current actor authority; already-dispatched native children reconcile after closure. | `test_candidate_services.py`; `test_interaction_coordinator.py` |
| Provider `replays` and guardian `deliveries` / Candidate runtime | Each resume journal and original message fixes a distinct private replay attempt. Its confirmed `sent` receipt proves a new complete pipe write with the original wire ID and sequence. Ordinary delivery receipts do not prove replay. `filtered` records the current Core authorization decision; prior in-flight attempts retain their actual provider state. | `test_candidate_runtime.py`; `test_candidate_execution.py`; `test_candidate_runtime_docker.py` |

Request observations use the original request cut, not poll-end or assignment time. Interleaved J17/J18 requests therefore retain distinct inputs; a measurement window entirely after that cut is empty, not moved forward. Feedback consumes its exact saved call observation. Source-selected record IDs attach to the measurement when inputs freeze; `measurement.record_ids` is not a list of every record belonging to its calls. Pending response projections postpone that measurement's end notification without changing its already-confirmed end Boundary; genuinely later results may still produce feedback for a retained actor. See `test_evaluation_sources.py`, `test_evaluation_projections.py` and `test_interaction_delivery_order.py`.

Lifecycle revalidates `system_advance` rather than treating every advance as either settled or permanently blocking. Failed/unconfirmed advances and unproven extensions remain blockers. This proof performs no advance, polling or provider acknowledgement, and does not replace call, control, execution/result, report or cleanup confirmation. `activity_ended_at` and `sealed_at` remain separate observed facts; neither follows solely from procedure exit. Open recorded execution-use intervals also block completion.

The bounded runner adds direct ProgramBindings, `on_request` observations and exact call feedback in one independent `create` system. Candidate `query_call`, `cancel_call` and `resume` now use the service gateway and replay evidence above. Continuous observations, schedules, background programs, Reward/Stop, trials and nonempty budget limits remain gated; shared artifact/tool services remain unsupported. The complete M3 capability set and cross-store coordinator authority are not claimed. Verification results and their exact source revisions are recorded separately in the implementation README.
