-- Frozen unversioned v0.2 schema, before migration ownership.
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
