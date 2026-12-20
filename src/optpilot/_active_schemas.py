"""Owned schemas for the active experiment, resource and SSH databases.

Published migration SQL is immutable: append a migration instead of changing an
existing statement, including its whitespace. Checksums detect incompatible
builds. Keep legacy_version fixed at the last unversioned v0.2 layout.
"""

from ._database_migrations import DatabaseSchema, Migration
from ._evaluation_schema import EVALUATION_LEDGER_V1_SQL

EVALUATION_ARCHIVE_APPLICATION_ID = 0x4F504C41  # OPLA

EXPERIMENT_BASE_SQL = """
CREATE TABLE IF NOT EXISTS blobs (
    id TEXT PRIMARY KEY, bytes BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY, artifact TEXT NOT NULL, revision INTEGER NOT NULL,
    spec TEXT NOT NULL, source_card TEXT, UNIQUE(artifact,revision)
);
CREATE TABLE IF NOT EXISTS version_manifests (
    version TEXT NOT NULL REFERENCES versions(id), digest TEXT NOT NULL, PRIMARY KEY(version,digest)
);
CREATE TABLE IF NOT EXISTS version_derivations (
    version TEXT PRIMARY KEY REFERENCES versions(id), base TEXT NOT NULL REFERENCES versions(id),
    summary TEXT NOT NULL, created TEXT NOT NULL, CHECK(version <> base)
);
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY, spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id),
    state TEXT NOT NULL, created TEXT NOT NULL, finished TEXT, error TEXT,
    cancelled INTEGER NOT NULL DEFAULT 0, generator_used INTEGER NOT NULL DEFAULT 0,
    generator_done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS trials (
    id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id), candidate TEXT NOT NULL,
    instance TEXT NOT NULL, repetition INTEGER NOT NULL, spec TEXT NOT NULL,
    UNIQUE(run,candidate,instance,repetition)
);
CREATE INDEX IF NOT EXISTS trials_by_run ON trials(run);
CREATE TABLE IF NOT EXISTS trial_replays (
    trial TEXT PRIMARY KEY REFERENCES trials(id) ON DELETE CASCADE,
    format TEXT NOT NULL, digest TEXT NOT NULL, bytes BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_run_plans (
    run TEXT PRIMARY KEY REFERENCES runs(id), spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_project (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_activities (
    run TEXT NOT NULL REFERENCES runs(id), stage TEXT NOT NULL, activity TEXT NOT NULL,
    owner TEXT NOT NULL UNIQUE, spec TEXT NOT NULL, settlement TEXT, settled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(run,stage,activity)
);
CREATE TABLE IF NOT EXISTS harbor_jobs (
    run TEXT PRIMARY KEY REFERENCES runs(id), job_id TEXT UNIQUE NOT NULL,
    directory TEXT NOT NULL, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    run TEXT NOT NULL REFERENCES runs(id), ordinal INTEGER NOT NULL,
    candidate TEXT NOT NULL REFERENCES versions(id), PRIMARY KEY(run,ordinal),
    UNIQUE(run,candidate)
);
CREATE TABLE IF NOT EXISTS generations (
    id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id), spec TEXT NOT NULL
);
"""

EXPERIMENT_OPTIONAL_SQL = """
CREATE TABLE IF NOT EXISTS manual_work (
                  run TEXT NOT NULL REFERENCES runs(id), trial TEXT NOT NULL REFERENCES trials(id),
                  state TEXT NOT NULL, operator TEXT, receipt TEXT, payload TEXT,
                  PRIMARY KEY(run,trial), UNIQUE(run,receipt));

CREATE TABLE IF NOT EXISTS ssh_attempts (run TEXT NOT NULL REFERENCES runs(id), trial TEXT NOT NULL,
               attempt INTEGER NOT NULL, target TEXT NOT NULL, job TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
               PRIMARY KEY(run,trial,attempt));

CREATE TABLE IF NOT EXISTS external_reports(
        run TEXT PRIMARY KEY REFERENCES runs(id), metadata TEXT NOT NULL, summary TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS external_bindings(
        run TEXT NOT NULL REFERENCES external_reports(run), kind TEXT NOT NULL, name TEXT NOT NULL,
        version TEXT NOT NULL REFERENCES versions(id), PRIMARY KEY(run,kind,name));

CREATE TABLE IF NOT EXISTS external_trials(
        run TEXT NOT NULL REFERENCES external_reports(run), external_id TEXT NOT NULL, spec TEXT NOT NULL,
        PRIMARY KEY(run,external_id));
"""

RESOURCE_SQL = """
CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY, spec TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS removed_offers (
    id TEXT PRIMARY KEY REFERENCES offers(id), removed TEXT NOT NULL);
CREATE VIEW IF NOT EXISTS registered_offers AS
    SELECT * FROM offers WHERE NOT EXISTS (
        SELECT 1 FROM removed_offers WHERE removed_offers.id=offers.id);
CREATE TABLE IF NOT EXISTS owners (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, plan TEXT NOT NULL,
    outcome TEXT NOT NULL, finished TEXT, started INTEGER);
CREATE TABLE IF NOT EXISTS allocations (
    owner TEXT NOT NULL REFERENCES owners(id), key TEXT NOT NULL,
    resource TEXT NOT NULL REFERENCES offers(id), amount TEXT NOT NULL,
    claim TEXT NOT NULL, history_key TEXT NOT NULL, created TEXT NOT NULL,
    state TEXT NOT NULL, observed TEXT NOT NULL DEFAULT '0', complete INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(owner, key));
CREATE INDEX IF NOT EXISTS allocations_resource ON allocations(resource, state);
CREATE INDEX IF NOT EXISTS allocations_history ON allocations(history_key, complete);
CREATE TRIGGER IF NOT EXISTS allocations_require_registered_offer
    BEFORE INSERT ON allocations
    WHEN EXISTS (SELECT 1 FROM removed_offers WHERE id=NEW.resource)
    BEGIN SELECT RAISE(ABORT, '该实验资源已删除，请重新检查运行计划。'); END;
CREATE TABLE IF NOT EXISTS evidence (
    resource TEXT NOT NULL, receipt TEXT NOT NULL, owner TEXT NOT NULL, key TEXT NOT NULL,
    capability TEXT NOT NULL, mode TEXT NOT NULL, unit TEXT NOT NULL,
    context TEXT NOT NULL, amount TEXT NOT NULL, complete INTEGER NOT NULL,
    created TEXT NOT NULL, epoch INTEGER NOT NULL, PRIMARY KEY(resource, receipt));
CREATE INDEX IF NOT EXISTS evidence_owner ON evidence(owner, key);
CREATE INDEX IF NOT EXISTS evidence_window ON evidence(resource, epoch);
CREATE TABLE IF NOT EXISTS durations (
    owner TEXT NOT NULL, receipt TEXT NOT NULL, history_key TEXT NOT NULL,
    context TEXT NOT NULL, amount TEXT NOT NULL, outcome TEXT NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY(owner, receipt));
CREATE INDEX IF NOT EXISTS durations_history ON durations(history_key, outcome);
"""

SSH_TARGET_SQL = """
CREATE TABLE IF NOT EXISTS targets (id TEXT PRIMARY KEY, name TEXT, host TEXT, python TEXT);
"""

EXPERIMENT_QUERY_SQL = """
CREATE INDEX runs_history ON runs(created DESC, id DESC);
CREATE INDEX runs_review_history ON runs(review, created DESC, id DESC);
CREATE INDEX trials_candidate_run ON trials(candidate, run);
CREATE INDEX trials_instance_run ON trials(instance, run);
CREATE INDEX generations_run ON generations(run);
CREATE INDEX external_bindings_version ON external_bindings(version,run);
CREATE INDEX derivations_base ON version_derivations(base, version);
CREATE TABLE version_edges (
    source TEXT NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    target TEXT NOT NULL, PRIMARY KEY(source,target)
);
CREATE INDEX version_edges_target ON version_edges(target,source);
INSERT OR IGNORE INTO version_edges
    SELECT versions.id, edge.value FROM versions, json_each(versions.spec,'$.dependencies') edge
    WHERE edge.type='text';
CREATE TRIGGER version_edges_insert AFTER INSERT ON versions BEGIN
    INSERT OR IGNORE INTO version_edges
        SELECT NEW.id,value FROM json_each(NEW.spec,'$.dependencies') WHERE type='text';
END;
CREATE TRIGGER version_edges_update AFTER UPDATE OF spec ON versions BEGIN
    DELETE FROM version_edges WHERE source=NEW.id;
    INSERT OR IGNORE INTO version_edges
        SELECT NEW.id,value FROM json_each(NEW.spec,'$.dependencies') WHERE type='text';
END;
CREATE TABLE review_versions (
    review TEXT NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    version TEXT NOT NULL, PRIMARY KEY(review,version)
);
CREATE INDEX review_versions_version ON review_versions(version,review);
INSERT OR IGNORE INTO review_versions
    SELECT reviews.id, edge.value FROM reviews, json_each(reviews.spec,'$.usedVersionIds') edge
    WHERE edge.type='text';
CREATE TRIGGER review_versions_insert AFTER INSERT ON reviews BEGIN
    INSERT OR IGNORE INTO review_versions
        SELECT NEW.id,value FROM json_each(NEW.spec,'$.usedVersionIds') WHERE type='text';
END;
CREATE TRIGGER review_versions_update AFTER UPDATE OF spec ON reviews BEGIN
    DELETE FROM review_versions WHERE review=NEW.id;
    INSERT OR IGNORE INTO review_versions
        SELECT NEW.id,value FROM json_each(NEW.spec,'$.usedVersionIds') WHERE type='text';
END;
"""

EXPERIMENT_TRIAL_QUERY_SQL = """
CREATE TABLE query_trials (
    origin TEXT NOT NULL CHECK(origin IN ('managed','import')),
    run TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    identity TEXT NOT NULL, candidate TEXT, instance TEXT, task TEXT, state TEXT,
    metrics TEXT NOT NULL, PRIMARY KEY(origin,run,identity)
);
CREATE INDEX query_trials_run_state ON query_trials(run,origin,state);
CREATE INDEX query_trials_groups ON query_trials(run,origin,candidate,task);
CREATE TABLE query_trial_versions (
    origin TEXT NOT NULL, run TEXT NOT NULL, identity TEXT NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY(origin,run,identity,version),
    FOREIGN KEY(origin,run,identity) REFERENCES query_trials(origin,run,identity) ON DELETE CASCADE
);
CREATE INDEX query_trial_versions_run ON query_trial_versions(run,origin,version);
"""
# This generated migration is deterministic. Like literal migration SQL, its
# emitted statements are immutable after release. Source records remain the
# authority; compact query rows can be rebuilt and are never exported as evidence.
for _table, _identity, _origin in (("trials", "id", "managed"), ("external_trials", "external_id", "import")):
    _columns = """json_extract({row}.spec,'$.candidateVersionId'),json_extract({row}.spec,'$.instanceVersionId'),
        json_extract({row}.spec,'$.taskVersionId'),json_extract({row}.spec,'$.state'),
        COALESCE(json_extract({row}.spec,'$.metrics'),'{{}}')"""
    EXPERIMENT_TRIAL_QUERY_SQL += f"""
INSERT INTO query_trials SELECT '{_origin}',run,{_identity},{_columns.format(row=_table)} FROM {_table};
INSERT OR IGNORE INTO query_trial_versions
    SELECT '{_origin}',{_table}.run,{_table}.{_identity},edge.value
    FROM {_table},json_each({_table}.spec,'$.usedVersionIds') edge WHERE edge.type='text';
CREATE TRIGGER query_{_table}_insert AFTER INSERT ON {_table} BEGIN
    INSERT INTO query_trials VALUES ('{_origin}',NEW.run,NEW.{_identity},{_columns.format(row="NEW")});
    INSERT OR IGNORE INTO query_trial_versions
        SELECT '{_origin}',NEW.run,NEW.{_identity},value FROM json_each(NEW.spec,'$.usedVersionIds') WHERE type='text';
END;
CREATE TRIGGER query_{_table}_update AFTER UPDATE ON {_table} BEGIN
    DELETE FROM query_trials WHERE origin='{_origin}' AND run=OLD.run AND identity=OLD.{_identity};
    INSERT INTO query_trials VALUES ('{_origin}',NEW.run,NEW.{_identity},{_columns.format(row="NEW")});
    INSERT OR IGNORE INTO query_trial_versions
        SELECT '{_origin}',NEW.run,NEW.{_identity},value FROM json_each(NEW.spec,'$.usedVersionIds') WHERE type='text';
END;
CREATE TRIGGER query_{_table}_delete AFTER DELETE ON {_table} BEGIN
    DELETE FROM query_trials WHERE origin='{_origin}' AND run=OLD.run AND identity=OLD.{_identity};
END;
"""

EVALUATION_INTERACTION_SQL = """-- Experiment migration 8: durable Candidate channels and request allocation.
CREATE TABLE evaluation_system_requests (
    system_id TEXT NOT NULL REFERENCES evaluation_systems(system_id),
    request_id TEXT NOT NULL,
    environment_version TEXT NOT NULL REFERENCES versions(id),
    operation TEXT NOT NULL,
    original_record_id TEXT NOT NULL UNIQUE REFERENCES evaluation_message_records(record_id),
    state TEXT NOT NULL CHECK(state IN ('open','closed')),
    reason TEXT CHECK(reason IN ('answered','withdrawn','expired')),
    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0),
    target_json TEXT CHECK(target_json IS NULL OR json_valid(target_json)),
    PRIMARY KEY(system_id,request_id),
    CHECK((state='closed') = (reason IS NOT NULL))
);
CREATE TABLE evaluation_reply_handles (
    handle TEXT PRIMARY KEY,
    system_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    request_revision INTEGER NOT NULL CHECK(request_revision > 0),
    measurement_id TEXT NOT NULL REFERENCES evaluation_measurements(measurement_id),
    actor_run_id TEXT NOT NULL REFERENCES evaluation_actors(run_id),
    decision TEXT NOT NULL,
    assignment_id TEXT NOT NULL REFERENCES evaluation_control_assignments(assignment_id),
    assignment_revision INTEGER NOT NULL CHECK(assignment_revision > 0),
    issued_at REAL NOT NULL,
    revoked_at REAL,
    FOREIGN KEY(system_id,request_id) REFERENCES evaluation_system_requests(system_id,request_id),
    UNIQUE(system_id,request_id,request_revision),
    CHECK(revoked_at IS NULL OR revoked_at >= issued_at)
);
CREATE UNIQUE INDEX evaluation_reply_handles_active
    ON evaluation_reply_handles(system_id,request_id) WHERE revoked_at IS NULL;
CREATE INDEX evaluation_reply_handles_owner
    ON evaluation_reply_handles(actor_run_id,measurement_id);
CREATE TABLE evaluation_program_messages (
    actor_run_id TEXT NOT NULL REFERENCES evaluation_actors(run_id),
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    message_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK(sequence > 0),
    envelope_blob TEXT NOT NULL REFERENCES blobs(id),
    first_recorded_at REAL NOT NULL,
    PRIMARY KEY(actor_run_id,direction,message_id),
    UNIQUE(actor_run_id,direction,sequence)
);
"""

EVALUATION_TRIAL_SQL = """-- Experiment migration 9: durable trial submission and count admission.
CREATE TABLE evaluation_trial_submissions (
    submission_id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    actor_run_id TEXT NOT NULL REFERENCES evaluation_actors(run_id),
    participant TEXT NOT NULL,
    candidate_version TEXT NOT NULL REFERENCES versions(id),
    instance_version TEXT NOT NULL REFERENCES versions(id),
    service_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    request_blob TEXT NOT NULL REFERENCES blobs(id),
    request_digest TEXT NOT NULL,
    accepted_at REAL NOT NULL,
    current_result_json TEXT NOT NULL CHECK(json_valid(current_result_json))
);
CREATE INDEX evaluation_trial_submissions_budget
    ON evaluation_trial_submissions(evaluation_run_id,participant);
"""

EVALUATION_TRIAL_COMPLETION_SQL = """-- Experiment migration 10: frozen completion and linked feedback attempts.
ALTER TABLE evaluation_trial_submissions ADD COLUMN abandoned_at REAL
    CHECK(abandoned_at IS NULL OR abandoned_at >= accepted_at);
CREATE TABLE evaluation_trial_completions (
    submission_id TEXT PRIMARY KEY REFERENCES evaluation_trial_submissions(submission_id),
    service_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    completion_blob TEXT NOT NULL REFERENCES blobs(id),
    feedback_input_blob TEXT NOT NULL REFERENCES blobs(id),
    admitted_at REAL NOT NULL
);
CREATE TABLE evaluation_trial_feedback_attempts (
    service_journal_id TEXT PRIMARY KEY REFERENCES evaluation_requests(journal_id),
    submission_id TEXT NOT NULL REFERENCES evaluation_trial_completions(submission_id),
    computation_id TEXT UNIQUE REFERENCES evaluation_computations(computation_id),
    feedback_succeeded INTEGER CHECK(feedback_succeeded IN (0,1)),
    CHECK(feedback_succeeded IS NULL OR computation_id IS NOT NULL)
);
CREATE UNIQUE INDEX evaluation_trial_feedback_pending
    ON evaluation_trial_feedback_attempts(submission_id) WHERE feedback_succeeded IS NULL;
CREATE INDEX evaluation_trial_measurements
    ON evaluation_measurements(trial_submission_id,measurement_id) WHERE trial_submission_id IS NOT NULL;
"""

EVALUATION_CANDIDATE_PROVENANCE_SQL = """-- Experiment migration 11: durable Generator publication, finish and organizer selection.
CREATE TABLE evaluation_generator_publications (
    actor_run_id TEXT NOT NULL REFERENCES evaluation_actors(run_id),
    candidate_version TEXT NOT NULL REFERENCES versions(id),
    service_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    published_at REAL NOT NULL,
    PRIMARY KEY(actor_run_id,candidate_version)
);
CREATE TABLE evaluation_generator_finishes (
    actor_run_id TEXT PRIMARY KEY REFERENCES evaluation_actors(run_id),
    service_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    finished_at REAL NOT NULL
);
CREATE TABLE evaluation_candidate_selections (
    selection_id TEXT PRIMARY KEY,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    participant TEXT NOT NULL,
    candidate_version TEXT NOT NULL REFERENCES versions(id),
    service_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    provenance_json TEXT NOT NULL CHECK(json_valid(provenance_json)),
    selected_at REAL NOT NULL,
    UNIQUE(evaluation_run_id,participant,candidate_version)
);
"""

EVALUATION_WALL_TIME_SQL = """-- Experiment migration 12: first committed participant admission.
CREATE TABLE evaluation_wall_time_windows (
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    participant TEXT NOT NULL,
    started_at REAL NOT NULL,
    PRIMARY KEY(evaluation_run_id,participant)
);
-- Historical admissions have timestamps but no shared commit sequence.
INSERT INTO evaluation_wall_time_windows(evaluation_run_id,participant,started_at)
    SELECT evaluation_run_id,participant,MIN(started_at) FROM (
        SELECT evaluation_run_id,participant,created_at AS started_at
        FROM evaluation_candidate_runs
        UNION ALL
        SELECT evaluation_run_id,participant,admitted_at AS started_at
        FROM evaluation_actors WHERE role='generator' AND managed=0 AND participant IS NOT NULL
    ) GROUP BY evaluation_run_id,participant;
CREATE TRIGGER evaluation_wall_time_candidate_start AFTER INSERT ON evaluation_candidate_runs BEGIN
    INSERT INTO evaluation_wall_time_windows(evaluation_run_id,participant,started_at)
        VALUES(NEW.evaluation_run_id,NEW.participant,NEW.created_at)
        ON CONFLICT(evaluation_run_id,participant) DO NOTHING;
END;
CREATE TRIGGER evaluation_wall_time_generator_start AFTER INSERT ON evaluation_actors
    WHEN NEW.role='generator' AND NEW.managed=0 AND NEW.participant IS NOT NULL BEGIN
    INSERT INTO evaluation_wall_time_windows(evaluation_run_id,participant,started_at)
        VALUES(NEW.evaluation_run_id,NEW.participant,NEW.admitted_at)
        ON CONFLICT(evaluation_run_id,participant) DO NOTHING;
END;
"""

EVALUATION_USAGE_ALLOCATION_SQL = """-- Experiment migration 13: confirmed UsageRecord scopes and splits.
CREATE TABLE evaluation_usage_allocations (
    cost_id TEXT PRIMARY KEY NOT NULL REFERENCES evaluation_usage(cost_id),
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    reporting_execution_id TEXT NOT NULL REFERENCES evaluation_executions(execution_id),
    meter TEXT NOT NULL,
    unit TEXT NOT NULL,
    input_blob TEXT NOT NULL REFERENCES blobs(id),
    attributed_at REAL NOT NULL,
    shares_json TEXT CHECK(shares_json IS NULL OR json_valid(shares_json)),
    computation_id TEXT UNIQUE REFERENCES evaluation_computations(computation_id),
    allocated_at REAL,
    CHECK((shares_json IS NULL) = (allocated_at IS NULL)),
    CHECK(computation_id IS NULL OR shares_json IS NOT NULL),
    CHECK(allocated_at IS NULL OR allocated_at >= attributed_at)
);
CREATE INDEX evaluation_usage_allocations_meter
    ON evaluation_usage_allocations(evaluation_run_id,meter,cost_id);
"""

EVALUATION_BUDGET_RESERVATION_SQL = """-- Experiment migration 14: cumulative meter holds.
CREATE TABLE evaluation_budget_reservations (
    reservation_id TEXT PRIMARY KEY NOT NULL,
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    backend_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    input_blob TEXT NOT NULL REFERENCES blobs(id),
    plan_blob TEXT NOT NULL REFERENCES blobs(id),
    held_at REAL NOT NULL,
    execution_id TEXT UNIQUE REFERENCES evaluation_executions(execution_id),
    staged_at REAL,
    closing_blob TEXT REFERENCES blobs(id),
    closed_at REAL,
    UNIQUE(backend_id,submission_id),
    CHECK((execution_id IS NULL) = (staged_at IS NULL)),
    CHECK((closing_blob IS NULL) = (closed_at IS NULL)),
    CHECK(staged_at IS NULL OR staged_at >= held_at),
    CHECK(closed_at IS NULL OR closed_at >= coalesce(staged_at,held_at))
);
CREATE INDEX evaluation_budget_reservations_open ON evaluation_budget_reservations(evaluation_run_id)
    WHERE closed_at IS NULL;
"""

EVALUATION_WALL_TIME_END_SQL = """-- Experiment migration 15: confirmed program activity ends.
CREATE TABLE evaluation_wall_time_program_ends (
    execution_id TEXT PRIMARY KEY NOT NULL REFERENCES evaluation_executions(execution_id),
    evaluation_run_id TEXT NOT NULL REFERENCES evaluation_runs(id),
    participant TEXT NOT NULL,
    actual_ended_at REAL NOT NULL,
    confirmed_at REAL NOT NULL,
    evidence_blob TEXT NOT NULL REFERENCES blobs(id),
    FOREIGN KEY(evaluation_run_id,participant) REFERENCES evaluation_wall_time_windows(evaluation_run_id,participant),
    CHECK(confirmed_at >= actual_ended_at)
);
CREATE INDEX evaluation_wall_time_program_ends_scope
    ON evaluation_wall_time_program_ends(evaluation_run_id,participant,actual_ended_at,execution_id);
"""

EVALUATION_CALLBACK_STREAMS_SQL = """-- Experiment migration 16: authenticated collection of local callback streams.
CREATE TABLE evaluation_callback_stream_connections (
    connection_id TEXT PRIMARY KEY NOT NULL REFERENCES evaluation_connections(connection_id),
    sender_id TEXT NOT NULL REFERENCES evaluation_message_streams(sender_id),
    registered_at REAL NOT NULL
);
CREATE INDEX evaluation_callback_stream_connections_sender ON evaluation_callback_stream_connections(sender_id);
"""

EVALUATION_EXACT_ADVANCE_INDEX_SQL = """-- Experiment migration 17: bound repeated exact-clock Stop scans.
CREATE INDEX evaluation_requests_exact_advance_clock
    ON evaluation_requests(connection_id,
        json_extract(progress_json,'$.system_advance.boundary.system_time'),
        json_extract(progress_json,'$.system_advance.boundary.position'),
        json_extract(progress_json,'$.system_advance.boundary.wall_time'),
        json_extract(progress_json,'$.system_advance.confirmed_at'))
    WHERE channel='adapter' AND method='advance'
      AND json_type(progress_json,'$.system_advance')='object';
"""

# A schedule cause key contains a 79-character scope and canonical proof JSON.
# The proof and its linked records remain the authority after an index lookup.
SCHEDULE_SCOPE_SQL = "substr(cause_key,1,79)"
SCHEDULE_CAUSE_SQL = "substr(cause_key,1,14)='task-schedule:'"
SCHEDULE_LOOKUP_SQL = {
    field: f"CASE WHEN json_valid(substr(cause_key,80)) THEN json_extract(substr(cause_key,80),'$.{field}') END"
    for field in ("identity", "trigger")
}
EVALUATION_SCHEDULE_LOOKUP_SQL = f"""-- Experiment migration 18: index schedule history and original proofs.
CREATE INDEX evaluation_computations_schedule_scope
    ON evaluation_computations(evaluation_run_id,purpose,{SCHEDULE_SCOPE_SQL})
    WHERE {SCHEDULE_CAUSE_SQL};
CREATE INDEX evaluation_computations_schedule_identity
    ON evaluation_computations(evaluation_run_id,purpose,{SCHEDULE_SCOPE_SQL},{SCHEDULE_LOOKUP_SQL["identity"]})
    WHERE {SCHEDULE_CAUSE_SQL};
CREATE INDEX evaluation_computations_schedule_trigger
    ON evaluation_computations(evaluation_run_id,purpose,{SCHEDULE_SCOPE_SQL},{SCHEDULE_LOOKUP_SQL["trigger"]})
    WHERE {SCHEDULE_CAUSE_SQL};
"""

EVALUATION_EXECUTION_USE_SQL = """-- Experiment migration 19: preserve ordered use intervals individually.
CREATE TABLE evaluation_execution_uses (
    measurement_id TEXT NOT NULL REFERENCES evaluation_measurements(measurement_id),
    ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
    execution_id TEXT NOT NULL REFERENCES evaluation_executions(execution_id),
    use_json TEXT NOT NULL CHECK(json_valid(use_json)
        AND json_type(use_json,'$.execution_id') IS 'text'
        AND json_extract(use_json,'$.execution_id')=execution_id
        AND json_type(use_json,'$.start') IS 'object'
        AND (json_type(use_json,'$.end') IS NULL OR json_type(use_json,'$.end') IS 'object')),
    PRIMARY KEY(measurement_id,ordinal)
) WITHOUT ROWID;
CREATE INDEX evaluation_execution_uses_by_execution
    ON evaluation_execution_uses(measurement_id,execution_id,ordinal);
INSERT INTO evaluation_execution_uses (measurement_id,ordinal,execution_id,use_json)
    SELECT m.measurement_id,j.key,json_extract(j.value,'$.execution_id'),j.value
    FROM evaluation_measurements m, json_each(m.execution_use_json) j;
UPDATE evaluation_measurements SET execution_use_json=CASE
    WHEN json_type(execution_use_json)='array' THEN '[]' END WHERE execution_use_json<>'[]';
"""

UNSETTLED_ADAPTER_ADVANCE_SQL = """channel='adapter' AND method='advance'
    AND (terminal_json IS NULL OR (json_extract(terminal_json,'$.outcome')='ok'
         AND json_type(progress_json,'$.system_advance') IS NULL))"""
EVALUATION_UNSETTLED_ADVANCE_SQL = f"""-- Experiment migration 20: isolate advances still needing reconciliation.
CREATE INDEX evaluation_requests_unsettled_advance
    ON evaluation_requests(channel,method,connection_id,parent_journal_id,journal_id)
    WHERE {UNSETTLED_ADAPTER_ADVANCE_SQL};
"""

EVALUATION_CALLBACK_POLL_SQL = """-- Experiment migration 21: find pending Callback evidence and original poll cuts.
CREATE INDEX evaluation_requests_pending_callback_sources
    ON evaluation_requests(connection_id)
    WHERE channel='adapter' AND method='poll'
      AND json_type(progress_json,'$.record_ingestion') IS NOT NULL
      AND json_type(progress_json,'$.callback_sources') IS NULL;
CREATE INDEX evaluation_requests_exact_poll_boundary
    ON evaluation_requests(connection_id,
        json_extract(progress_json,'$.record_ingestion.ingestion_boundary.position'),
        json_extract(progress_json,'$.record_ingestion.ingestion_boundary.wall_time'))
    WHERE channel='adapter' AND method='poll'
      AND json_type(progress_json,'$.record_ingestion') IS NOT NULL;
"""

EVALUATION_CALLBACK_PROOF_SQL = """-- Experiment migration 22: retain one compact proof per new Callback poll.
CREATE TABLE evaluation_callback_poll_proofs (
    poll_order INTEGER PRIMARY KEY,
    poll_journal_id TEXT NOT NULL UNIQUE REFERENCES evaluation_requests(journal_id),
    connection_id TEXT NOT NULL REFERENCES evaluation_connections(connection_id),
    start_offset INTEGER NOT NULL CHECK(start_offset>=0),
    end_offset INTEGER NOT NULL CHECK(end_offset>=start_offset),
    base_digest TEXT NOT NULL CHECK(length(base_digest)=64),
    prefix_digest TEXT NOT NULL CHECK(length(prefix_digest)=64),
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64),
    provider_generation INTEGER CHECK(provider_generation>0)
);
CREATE INDEX evaluation_callback_proofs_by_connection
    ON evaluation_callback_poll_proofs(connection_id,poll_order);
CREATE UNIQUE INDEX evaluation_callback_proofs_by_generation
    ON evaluation_callback_poll_proofs(connection_id,provider_generation)
    WHERE provider_generation IS NOT NULL;
CREATE INDEX evaluation_callback_proofs_pending
    ON evaluation_callback_poll_proofs(connection_id,poll_order)
    WHERE provider_generation IS NULL;
CREATE TABLE evaluation_callback_prefix_records (
    connection_id TEXT NOT NULL REFERENCES evaluation_connections(connection_id),
    offset INTEGER NOT NULL CHECK(offset>0),
    record_id TEXT NOT NULL REFERENCES evaluation_message_records(record_id),
    PRIMARY KEY(connection_id,offset),
    UNIQUE(connection_id,record_id)
) WITHOUT ROWID;
CREATE INDEX evaluation_requests_pending_poll
    ON evaluation_requests(connection_id)
    WHERE channel='adapter' AND method='poll' AND json_type(progress_json,'$.record_ingestion') IS NULL
      AND (terminal_json IS NULL OR json_extract(terminal_json,'$.outcome')='ok');
"""

EVALUATION_CALLBACK_SOURCE_LOOKUP_SQL = """-- Experiment migration 23: index verified native source associations.
CREATE TABLE evaluation_callback_source_originals (
    provider_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    raw_json TEXT NOT NULL CHECK(json_valid(raw_json)),
    PRIMARY KEY(provider_id,source_id)
) WITHOUT ROWID;
CREATE TABLE evaluation_callback_source_associations (
    connection_id TEXT NOT NULL REFERENCES evaluation_connections(connection_id),
    provider_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    record_id TEXT NOT NULL UNIQUE REFERENCES evaluation_message_records(record_id),
    position INTEGER NOT NULL CHECK(position>0),
    references_json TEXT CHECK(references_json IS NULL OR json_type(references_json)='array'),
    PRIMARY KEY(connection_id,source_id),
    FOREIGN KEY(provider_id,source_id) REFERENCES evaluation_callback_source_originals(provider_id,source_id)
) WITHOUT ROWID;
CREATE TABLE evaluation_callback_source_event_ids (
    connection_id TEXT NOT NULL REFERENCES evaluation_connections(connection_id),
    event TEXT NOT NULL,
    identity_field TEXT NOT NULL,
    native_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position>0),
    record_id TEXT NOT NULL REFERENCES evaluation_callback_source_associations(record_id),
    PRIMARY KEY(connection_id,event,identity_field,native_id,position)
) WITHOUT ROWID;
CREATE TEMP TABLE callback_source_backfill AS
    SELECT p.connection_id, c.environment_version,
           CASE WHEN p.connection_id=json_extract(p.progress_json,'$.callback_sources.metadata.connection_id')
                     AND c.system_id=json_extract(p.progress_json,'$.callback_sources.metadata.system_id')
                     AND c.environment_version=p.environment_version AND c.evaluation_run_id=p.evaluation_run_id
                     AND c.resolution_json=json_extract(p.progress_json,'$.adapter_transport.binding')
                     AND json_extract(c.resolution_json,'$.provider_id')
                         =json_extract(p.progress_json,'$.callback_sources.metadata.provider_id')
               THEN json_extract(c.resolution_json,'$.provider_id') END AS provider_id,
           json_extract(item.value,'$.source.source_id') AS source_id,
           json_remove(json_extract(item.value,'$.source'),'$.resolved_references') AS raw_json,
           json_extract(item.value,'$.source.resolved_references') AS references_json,
           r.record_id, r.position
    FROM evaluation_requests p
    LEFT JOIN evaluation_connections c USING(connection_id)
    JOIN json_each(p.progress_json,'$.callback_sources.metadata.messages') item
    LEFT JOIN evaluation_message_records r
        ON r.record_id=json_extract(p.progress_json,'$.callback_sources.record_ids[' || item.key || ']')
        AND r.message_id=json_extract(item.value,'$.message_id') AND r.system_id=c.system_id
        AND r.sender_id=(SELECT s.sender_id FROM evaluation_callback_stream_connections s
                         WHERE s.connection_id=p.connection_id)
    WHERE p.channel='adapter' AND p.method='poll' AND json_type(item.value,'$.source')='object';
INSERT INTO evaluation_callback_source_originals
    SELECT DISTINCT provider_id,source_id,raw_json FROM callback_source_backfill;
INSERT INTO evaluation_callback_source_associations
    SELECT DISTINCT connection_id,provider_id,source_id,record_id,position,references_json FROM callback_source_backfill;
INSERT INTO evaluation_callback_source_event_ids
    WITH fields AS (
        SELECT DISTINCT e.id AS environment_version, json_extract(ref.value,'$.source_event') AS event,
                        json_extract(ref.value,'$.identity_field') AS identity_field
        FROM (SELECT DISTINCT environment_version FROM callback_source_backfill) used
        JOIN versions e ON e.id=used.environment_version
        JOIN versions i ON i.id=json_extract(e.spec,'$.document.spec.environment_interface')
        JOIN json_each(i.spec,'$.document.spec.events') declaration
        JOIN json_each(declaration.value,'$.source_references') ref
    )
    SELECT DISTINCT s.connection_id,f.event,f.identity_field,data.value,s.position,s.record_id
    FROM callback_source_backfill s
    JOIN fields f USING(environment_version)
    JOIN json_each(s.raw_json,'$.payload.data') data ON data.key=f.identity_field AND data.type='text'
    WHERE json_extract(s.raw_json,'$.payload.type')='event' AND json_extract(s.raw_json,'$.payload.event')=f.event
      AND json_type(s.raw_json,'$.payload.data')='object';
DROP TABLE callback_source_backfill;
"""

# Index the usual explicit Evaluation claim. The activity reader verifies
# each selected claim against its links and cause. Shapes with nested links
# or without a unique explicit claim still require graph resolution.
_EVALUATION_EXECUTION_ACTIVITY_SCOPE = """CASE
    WHEN json_type(links_json)='array'
     AND json_extract(links_json,'$[0].kind')='evaluation_run'
     AND json_type(links_json,'$[0].id')='text'
     AND NOT EXISTS (
        SELECT 1 FROM json_each(links_json)
        WHERE CASE WHEN type<>'object' THEN 1 ELSE
            json_extract(value,'$.kind') IS NULL OR
            json_extract(value,'$.kind') NOT IN ('evaluation_run','program_run','measurement','call') OR
            (key<>0 AND json_extract(value,'$.kind')='evaluation_run')
        END
     )
    THEN json_extract(links_json,'$[0].id')
END"""

EVALUATION_EXECUTION_ACTIVITY_SQL = f"""-- Experiment migration 24: keyset pages for direct executions.
CREATE TABLE evaluation_activity_execution_scope (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL UNIQUE,
    evaluation_run_id TEXT
);
CREATE INDEX evaluation_activity_executions_by_owner
    ON evaluation_activity_execution_scope(evaluation_run_id,sequence);
CREATE TABLE evaluation_activity_execution_revision (
    id INTEGER PRIMARY KEY CHECK(id=1),
    revision INTEGER NOT NULL
);
INSERT INTO evaluation_activity_execution_revision VALUES (1,0);
INSERT INTO evaluation_activity_execution_scope
    SELECT rowid, execution_id, {_EVALUATION_EXECUTION_ACTIVITY_SCOPE}
    FROM evaluation_executions ORDER BY rowid;
CREATE TRIGGER evaluation_activity_execution_insert
    AFTER INSERT ON evaluation_executions BEGIN
        INSERT INTO evaluation_activity_execution_scope(execution_id,evaluation_run_id)
        SELECT execution_id, {_EVALUATION_EXECUTION_ACTIVITY_SCOPE}
        FROM evaluation_executions WHERE execution_id=NEW.execution_id;
    END;
CREATE TRIGGER evaluation_activity_execution_update
    AFTER UPDATE OF links_json,cause_journal_id ON evaluation_executions
    WHEN NEW.links_json IS NOT OLD.links_json OR NEW.cause_journal_id IS NOT OLD.cause_journal_id BEGIN
        UPDATE evaluation_activity_execution_scope SET evaluation_run_id=(
            SELECT {_EVALUATION_EXECUTION_ACTIVITY_SCOPE}
            FROM evaluation_executions WHERE execution_id=NEW.execution_id
        ) WHERE execution_id=NEW.execution_id;
        UPDATE evaluation_activity_execution_revision SET revision=revision+1 WHERE id=1;
    END;
CREATE TRIGGER evaluation_activity_execution_delete
    AFTER DELETE ON evaluation_executions BEGIN
        DELETE FROM evaluation_activity_execution_scope WHERE execution_id=OLD.execution_id;
        UPDATE evaluation_activity_execution_revision SET revision=revision+1 WHERE id=1;
    END;
"""

PENDING_CALL_INSPECTION_SQL = """channel='adapter' AND method='inspect_call'
    AND (terminal_json IS NULL OR json_extract(progress_json,'$.call_reconciliation.observations[#-1].response_kind')
        IS NOT json_extract(terminal_json,'$.outcome'))"""
EVALUATION_PENDING_CALL_INSPECTION_SQL = f"""-- Experiment migration 25: select the original inspections still needing reconciliation.
CREATE INDEX evaluation_requests_pending_call_inspect
    ON evaluation_requests(evaluation_run_id,connection_id)
    WHERE {PENDING_CALL_INSPECTION_SQL};
"""

EVALUATION_CALL_FEEDBACK_SQL = """-- Experiment migration 26: find the original receipts for one call.
CREATE INDEX evaluation_requests_call_feedback
    ON evaluation_requests(connection_id,json_extract(progress_json,'$.call_reconciliation.call_id'))
    WHERE channel='adapter' AND method IN ('submit_call','inspect_call','cancel_call');
"""

REFRESHABLE_ADAPTER_ADVANCE_SQL = """channel='adapter' AND method='advance'
    AND json_type(progress_json,'$.system_advance') IS NULL"""
EVALUATION_ADVANCE_REFRESH_SQL = f"""-- Experiment migration 27: find advances without a confirmed receipt.
CREATE INDEX evaluation_requests_refreshable_advance
    ON evaluation_requests(evaluation_run_id,environment_version)
    WHERE {REFRESHABLE_ADAPTER_ADVANCE_SQL};
"""

EXPERIMENT_SCHEMA = DatabaseSchema(
    name="experiments",
    migrations=(
        Migration(1, EXPERIMENT_BASE_SQL),
        Migration(2, EXPERIMENT_OPTIONAL_SQL),
        Migration(3, EXPERIMENT_QUERY_SQL),
        Migration(4, EXPERIMENT_TRIAL_QUERY_SQL),
        Migration(5, "CREATE INDEX runs_state_history ON runs(state,created DESC,id DESC);"),
        Migration(
            6, "CREATE INDEX external_trial_public_id ON external_trials(run,json_extract(spec,'$.id'));"
        ),
        Migration(7, EVALUATION_LEDGER_V1_SQL),
        Migration(8, EVALUATION_INTERACTION_SQL),
        Migration(9, EVALUATION_TRIAL_SQL),
        Migration(10, EVALUATION_TRIAL_COMPLETION_SQL),
        Migration(11, EVALUATION_CANDIDATE_PROVENANCE_SQL),
        Migration(12, EVALUATION_WALL_TIME_SQL),
        Migration(13, EVALUATION_USAGE_ALLOCATION_SQL),
        Migration(14, EVALUATION_BUDGET_RESERVATION_SQL),
        Migration(15, EVALUATION_WALL_TIME_END_SQL),
        Migration(16, EVALUATION_CALLBACK_STREAMS_SQL),
        Migration(17, EVALUATION_EXACT_ADVANCE_INDEX_SQL),
        Migration(18, EVALUATION_SCHEDULE_LOOKUP_SQL),
        Migration(19, EVALUATION_EXECUTION_USE_SQL),
        Migration(20, EVALUATION_UNSETTLED_ADVANCE_SQL),
        Migration(21, EVALUATION_CALLBACK_POLL_SQL),
        Migration(22, EVALUATION_CALLBACK_PROOF_SQL),
        Migration(23, EVALUATION_CALLBACK_SOURCE_LOOKUP_SQL),
        Migration(24, EVALUATION_EXECUTION_ACTIVITY_SQL),
        Migration(25, EVALUATION_PENDING_CALL_INSPECTION_SQL),
        Migration(26, EVALUATION_CALL_FEEDBACK_SQL),
        Migration(27, EVALUATION_ADVANCE_REFRESH_SQL),
        Migration(
            28,
            """CREATE TABLE measurement_replays (
            measurement_id TEXT PRIMARY KEY REFERENCES evaluation_measurements(measurement_id),
            metadata TEXT NOT NULL, digest TEXT NOT NULL, payload BLOB NOT NULL
        );""",
        ),
    ),
    required_legacy_tables=frozenset({"blobs", "versions", "reviews", "runs", "trials"}),
    legacy_version=2,
)
RESOURCE_SCHEMA = DatabaseSchema(
    name="resources",
    migrations=(Migration(1, RESOURCE_SQL),),
    required_legacy_tables=frozenset({"offers", "owners", "allocations", "evidence"}),
    legacy_version=1,
)
SSH_TARGET_SCHEMA = DatabaseSchema(
    name="ssh-targets",
    migrations=(Migration(1, SSH_TARGET_SQL),),
    required_legacy_tables=frozenset({"targets"}),
    legacy_version=1,
)
