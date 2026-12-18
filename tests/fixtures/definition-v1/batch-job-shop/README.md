# Real batch job-shop fixture

`tests/core/_batch_real_fixture.py` builds canonical saved definitions with two
fixed dispatch-weight Candidates. The simulator and `ft06_small.yaml` are exact
copies of the existing example, checked against pinned SHA-256 values and the
original repository files on every build. `provenance.json` records their paths
and bytes, plus the genuine installed PyYAML 6.0.3 Python sources and license.
No C extension, runtime installation or YAML stub is required by the frozen
worker bundle.

The worker calls the original simulator. Context returns JSON null; argument
scope and permissions run their declared checks; score reads actual
`call_result` records and computes makespan. The procedure uses native
ProgramStart/ServiceRequest messages, waits for confirmed measurement states,
then requests score and cleanup. It makes at most one explicit same-ID retry
per request, then waits for the gateway's updated replies. It contains no
expected scores and does not infer completion from
sleeping.

The builder accepts callbacks for the simulation BackendBinding, composed
Adapter ProgramRef and trusted procedure interpreter. Source composition may
add host files but cannot change the fixture's existing bytes. Optional procedure
backend metadata is returned separately from the authored RuntimeSettings.

Expected makespans 23 and 18 are integration-test assertions only. Building this
fixture does not claim that an Evaluation, Adapter host or isolated backend has
executed successfully.
