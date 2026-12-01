-- Frozen unversioned v0.2 schema, before migration ownership.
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
