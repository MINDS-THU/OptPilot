"""Owned schemas for the active experiment, resource and SSH databases.

Published migration SQL is immutable: append a migration instead of changing an
existing statement, including its whitespace. Checksums detect incompatible
builds. Keep legacy_version fixed at the last unversioned v0.2 layout.
"""

from ._database_migrations import DatabaseSchema, Migration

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
