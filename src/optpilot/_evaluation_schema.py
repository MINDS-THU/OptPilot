"""Published abstraction ledger schema for experiment migration 7.

This SQL is a persisted migration contract. Do not change it after publication;
append another migration for later schema changes. Its exact documentation and
fixture copies are checked by test_definition_ledger_contract.py.
"""

EVALUATION_LEDGER_V1_SQL = """-- Experiment migration 7: selected abstraction ledger encoding v1.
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
"""
