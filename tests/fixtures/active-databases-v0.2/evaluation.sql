-- Native evaluation produced by unmodified Core v0.2.0, before schema migrations.
-- Frozen inputs and completed attempt are intentional regression evidence.
BEGIN TRANSACTION;
CREATE TABLE blobs (
            id TEXT PRIMARY KEY, bytes BLOB NOT NULL
        );
INSERT INTO "blobs" VALUES('blob:sha256:a9d05d71890e1335ea62d80bc733f7d471294cdba358f6f04cfcddf2d699e27f',X'6465662067726164652863616E6469646174652C20636F6E74657874293A0A2020202072657475726E207B276D657472696373273A207B2773636F7265273A2063616E6469646174655B2778275D202A20327D2C202765766964656E6365273A207B2772656365697074273A20276C65676163792D65766964656E6365277D7D0A');
CREATE TABLE generations (
            id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id), spec TEXT NOT NULL
        );
CREATE TABLE harbor_jobs (
            run TEXT PRIMARY KEY REFERENCES runs(id), job_id TEXT UNIQUE NOT NULL,
            directory TEXT NOT NULL, report TEXT NOT NULL
        );
CREATE TABLE proposals (
            run TEXT NOT NULL REFERENCES runs(id), ordinal INTEGER NOT NULL,
            candidate TEXT NOT NULL REFERENCES versions(id), PRIMARY KEY(run,ordinal),
            UNIQUE(run,candidate)
        );
CREATE TABLE resource_activities (
            run TEXT NOT NULL REFERENCES runs(id), stage TEXT NOT NULL, activity TEXT NOT NULL,
            owner TEXT NOT NULL UNIQUE, spec TEXT NOT NULL, settlement TEXT, settled INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(run,stage,activity)
        );
INSERT INTO "resource_activities" VALUES('run-legacy-0-2','attempt','trial-acf6ba3089d3c6b1996f2ed46d8d3a3e0800c126336d74b0fe1b279601fac327/1','exec-457c27c8cda9ef76e130d4b73e6944c63423d5014be3833870b587f58a46951b','{"acquired":true,"attempt":1,"candidateVersionId":"v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56","claims":[],"context":{"candidateVersionId":"v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56","instanceVersionId":"v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","runner":"trusted-local-python","target":"local","taskVersionId":"v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623"},"instanceVersionId":"v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","items":[],"taskVersionId":"v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623","trialId":"trial-acf6ba3089d3c6b1996f2ed46d8d3a3e0800c126336d74b0fe1b279601fac327"}','{"elapsedSeconds":0.0208974169800058,"observations":[],"outcome":"succeeded","started":true}',1);
CREATE TABLE resource_project (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL
        );
INSERT INTO "resource_project" VALUES(1,'0cea1f49-e5ae-4f10-8edd-15cbadd9f35e');
CREATE TABLE resource_run_plans (
            run TEXT PRIMARY KEY REFERENCES runs(id), spec TEXT NOT NULL
        );
INSERT INTO "resource_run_plans" VALUES('run-legacy-0-2','{"budgetIssues":[],"canStartNext":true,"coverage":"known","coverageIssues":[],"coverageTotals":[],"durationEstimates":[],"dynamicCandidates":false,"items":[],"observedAt":"2026-11-30T20:48:01.656+00:00","placement":{"controller":"local","evaluator":"local-python","generator":null,"target":"local"},"planId":"plan-d5a1305a6ca1b8ab53e886ebcf3a26d8f6892c80e0c015708eb3248e7d556401","plannedTrials":1,"ready":true,"retryCoverageIssues":[],"reviewId":"study-12bd855ff6821743e8b046ef3f9595ece4ea0e341838957e1319a7fdda0c5d05","runner":"trusted-local-python"}');
CREATE TABLE reviews (
            id TEXT PRIMARY KEY, spec TEXT NOT NULL
        );
INSERT INTO "reviews" VALUES('study-12bd855ff6821743e8b046ef3f9595ece4ea0e341838957e1319a7fdda0c5d05','{"candidateVersionIds":["v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56"],"direction":"maximize","environmentVersionIds":[],"generationBudget":0,"id":"study-12bd855ff6821743e8b046ef3f9595ece4ea0e341838957e1319a7fdda0c5d05","instanceVersionIds":["v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee"],"metric":"score","plannedTrials":1,"repetitions":1,"retries":0,"runner":"trusted-local-python","seed":0,"suiteVersionIds":[],"taskVersionIds":["v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623"],"timeoutSeconds":60,"title":"Legacy evaluation","usedVersionIds":["v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623","v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56"]}');
CREATE TABLE runs (
            id TEXT PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id),
            state TEXT NOT NULL, created TEXT NOT NULL, finished TEXT, error TEXT,
            cancelled INTEGER NOT NULL DEFAULT 0, generator_used INTEGER NOT NULL DEFAULT 0,
            generator_done INTEGER NOT NULL DEFAULT 0
        );
INSERT INTO "runs" VALUES('run-legacy-0-2','study-12bd855ff6821743e8b046ef3f9595ece4ea0e341838957e1319a7fdda0c5d05','succeeded','2026-11-30T20:48:01.651+00:00','2026-11-30T20:48:01.679+00:00',NULL,0,0,0);
CREATE TABLE trial_replays (
            trial TEXT PRIMARY KEY REFERENCES trials(id) ON DELETE CASCADE,
            format TEXT NOT NULL, digest TEXT NOT NULL, bytes BLOB NOT NULL
        );
CREATE TABLE trials (
            id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id), candidate TEXT NOT NULL,
            instance TEXT NOT NULL, repetition INTEGER NOT NULL, spec TEXT NOT NULL,
            UNIQUE(run,candidate,instance,repetition)
        );
INSERT INTO "trials" VALUES('trial-acf6ba3089d3c6b1996f2ed46d8d3a3e0800c126336d74b0fe1b279601fac327','run-legacy-0-2','v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56','v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee',1,'{"attempts":[{"elapsedSeconds":0.0208974169800058,"evidence":{"receipt":"legacy-evidence"},"finishedAt":"2026-11-30T20:48:01.678+00:00","metrics":{"score":6},"number":1,"startedAt":"2026-11-30T20:48:01.656+00:00","state":"succeeded","usedVersionIds":["v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56","v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623"],"workerPid":31674}],"candidateVersionId":"v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56","coordinateVersionIds":["v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56","v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623"],"evidence":{"receipt":"legacy-evidence"},"id":"trial-acf6ba3089d3c6b1996f2ed46d8d3a3e0800c126336d74b0fe1b279601fac327","instanceVersionId":"v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","metrics":{"score":6},"repetition":1,"seed":213930606634565,"state":"succeeded","taskVersionId":"v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623","usedVersionIds":["v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56","v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee","v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623"]}');
CREATE TABLE version_derivations (
            version TEXT PRIMARY KEY REFERENCES versions(id), base TEXT NOT NULL REFERENCES versions(id),
            summary TEXT NOT NULL, created TEXT NOT NULL, CHECK(version <> base)
        );
CREATE TABLE version_manifests (
            version TEXT NOT NULL REFERENCES versions(id), digest TEXT NOT NULL, PRIMARY KEY(version,digest)
        );
INSERT INTO "version_manifests" VALUES('v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623','ef7d190850470fc61d888aa4b4b1180d9e6b0330e4c3c2bc8e6f856460678758');
INSERT INTO "version_manifests" VALUES('v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee','ef7d190850470fc61d888aa4b4b1180d9e6b0330e4c3c2bc8e6f856460678758');
INSERT INTO "version_manifests" VALUES('v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56','ef7d190850470fc61d888aa4b4b1180d9e6b0330e4c3c2bc8e6f856460678758');
CREATE TABLE versions (
            id TEXT PRIMARY KEY, artifact TEXT NOT NULL, revision INTEGER NOT NULL,
            spec TEXT NOT NULL, source_card TEXT, UNIQUE(artifact,revision)
        );
INSERT INTO "versions" VALUES('v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623','score',1,'{"decisionContract":{"format":"parameters","schema":{"x":{"valueType":"int"}}},"dependencies":[],"evaluator":"grade.py:grade","fileRefs":{"grade.py":"blob:sha256:a9d05d71890e1335ea62d80bc733f7d471294cdba358f6f04cfcddf2d699e27f"},"id":"score","kind":"task","metrics":["score"],"name":"Frozen score"}',NULL);
INSERT INTO "versions" VALUES('v-e8a1dafae44e649782f083332097f0e40be8ae91b79a10d00580c601d34939ee','case',1,'{"dependencies":["v-7c52319fa44889914eba3b5ae6f77a16175e67d98b909421630fb1e7fb7ab623"],"fileRefs":{},"id":"case","kind":"instance","name":"case","parameters":{},"task":"score"}',NULL);
INSERT INTO "versions" VALUES('v-ce41fffc9ea8f4346c017de2076b415a82de4c77cd4633b0f1b85ae13771df56','choice',1,'{"dependencies":[],"fileRefs":{},"format":"parameters","id":"choice","kind":"candidate","name":"Original candidate","value":{"x":3}}',NULL);
CREATE INDEX trials_by_run ON trials(run);
COMMIT;
