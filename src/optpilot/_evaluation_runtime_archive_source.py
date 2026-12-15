"""Read the owning ledger facts for an Evaluation runtime archive."""

from contextlib import contextmanager
from functools import lru_cache
from heapq import merge

from ._evaluation_activity_queries import _ExecutionGraph, _GRAPH_NODES, _QueryTooLarge
from ._experiment_store import read_database
from .definition_store import _read_record
from .evaluation_queries import _evaluation_definition
from .evaluation_report_bundle import _canonical, _text, _timestamp


MAX_ITEMS = 4096
MAX_ITEM_BYTES = 8 * 1024 * 1024
MAX_EVIDENCE_BYTES = 48 * 1024 * 1024
MAX_MEASUREMENT_REFERENCES = 250_000
MAX_SOURCE_REFERENCES = 2_000_000

_CALL_SQL = """FROM evaluation_calls c
    JOIN evaluation_actors a ON a.run_id=c.actor_run_id
    JOIN evaluation_measurements m ON m.measurement_id=c.measurement_id
    JOIN evaluation_connections n ON n.connection_id=m.connection_id
    WHERE a.evaluation_run_id=? AND m.evaluation_run_id=a.evaluation_run_id
    AND n.evaluation_run_id=m.evaluation_run_id"""
_MEASUREMENT_SQL = """FROM evaluation_measurements m
    JOIN evaluation_connections c ON c.connection_id=m.connection_id
    WHERE m.evaluation_run_id=? AND c.evaluation_run_id=m.evaluation_run_id"""
_EXCLUSIVE_SQL = """NOT EXISTS (SELECT 1 FROM evaluation_connections o
       WHERE o.system_id=c.system_id AND o.evaluation_run_id<>c.evaluation_run_id)"""


def validate_run(run):
    _text(run["evaluation_version"], fixed=True)
    _text(run["evaluation_run_id"])
    times = [_timestamp(run[key]) for key in ("allocated_at", "admitted_at", "activity_ended_at", "sealed_at")]
    if times != sorted(times):
        raise ValueError("The Evaluation runtime archive run timestamps are out of order.")


def _run(db, version, run_id):
    _text(version, fixed=True)
    _text(run_id)
    _evaluation_definition(db, version)
    row = db.execute("""SELECT evaluation_version,id AS evaluation_run_id,
        allocated_at,admitted_at,activity_ended_at,sealed_at
        FROM evaluation_runs WHERE id=? AND evaluation_version=?""", (run_id, version)).fetchone()
    if row is None:
        raise ValueError("Unknown Evaluation run for this fixed version.")
    if row["sealed_at"] is None or row["activity_ended_at"] is None:
        raise ValueError("Only a sealed Evaluation run can be bundled.")
    run = dict(row)
    validate_run(run)
    return run


def _bounded(rows):
    rows = rows.fetchmany(MAX_ITEMS + 1)
    if len(rows) > MAX_ITEMS:
        raise ValueError("Evaluation runtime archive exceeds its record-count limit.")
    return rows


class _PayloadReader:
    def __init__(self, db, budget=None):
        self.db = db
        self.remaining = MAX_EVIDENCE_BYTES if budget is None else budget

    def read(self, table, identity_column, identity, field):
        # All identifiers here are supplied by fixed internal call sites.
        columns = f"FROM {table} WHERE {identity_column}=?"
        row = self.db.execute(f"SELECT length(CAST({field} AS BLOB)) {columns}", (identity,)).fetchone()
        if row is None or row[0] is None:
            raise ValueError("Referenced runtime evidence is missing.")
        if row[0] > min(MAX_ITEM_BYTES, self.remaining):
            raise ValueError("Evaluation runtime archive exceeds its evidence size limit.")
        self.remaining -= row[0]
        return self.db.execute(f"SELECT {field} {columns}", (identity,)).fetchone()[0]


def _record_ids(payload, *, limit=None):
    ids = _canonical(payload.encode("utf-8"))
    if not isinstance(ids, list) or len(ids) > (MAX_ITEMS if limit is None else limit):
        raise ValueError("Invalid or oversized runtime system record references.")
    for value in ids:
        _text(value)
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate runtime system record references.")
    return ids


def _execution_scope(db, run_id):
    if db.execute("PRAGMA user_version").fetchone()[0] < 24:
        return _ExecutionGraph(db)
    roots = db.execute("""SELECT execution_id,evaluation_run_id FROM evaluation_activity_execution_scope
        WHERE evaluation_run_id=? OR evaluation_run_id IS NULL ORDER BY sequence LIMIT ?""",
                       (run_id, _GRAPH_NODES + 1)).fetchall()
    if len(roots) > _GRAPH_NODES:
        raise _QueryTooLarge
    indexed = {row["execution_id"] for row in roots if row["evaluation_run_id"] is not None}
    graph = _ExecutionGraph(db, [row["execution_id"] for row in roots])
    if any(graph.owners[identity] != {run_id} for identity in indexed):
        raise ValueError("Execution ownership index differs from its fixed links.")
    # The graph may traverse an execution owned by this run through an
    # exceptional root. Include it when its own transitive owners agree.
    return graph


def _executions(db, payload, run_id):
    try:
        graph = _execution_scope(db, run_id)
    except _QueryTooLarge as error:
        raise ValueError("Execution ownership exceeds the Evaluation runtime archive graph limit.") from error
    items, shared = [], 0
    selected = sorted(graph.nodes, key=lambda identity: graph.nodes[identity]["rowid"])
    for identity in selected:
        owners = graph.owners[identity]
        if run_id not in owners:
            continue
        if owners != {run_id}:
            shared += 1
            continue
        items.append(_execution_item(db, payload, identity, graph.nodes[identity]["rowid"]))
    return items, shared


def _execution_item(db, payload, identity, rowid):
    row = db.execute("""SELECT execution_id AS id,created_at,updated_at,
        CASE WHEN length(json_extract(state_json,'$.status'))<=32
             THEN json_extract(state_json,'$.status') END AS status,
        json_type(state_json,'$.uncertainty') AS uncertainty_type
        FROM evaluation_executions WHERE rowid=?""", (rowid,)).fetchone()
    item = dict(row)
    uncertainty_type = item.pop("uncertainty_type")
    if uncertainty_type not in ("true", "false"):
        raise ValueError("Invalid saved execution uncertainty.")
    item["uncertainty"] = uncertainty_type == "true"
    item["result_json"] = payload.read("evaluation_executions", "execution_id", identity, "result_json")
    return item


def _record_reference(references, identity, *, system_id, environment_version, call_id=None,
                      measurement_id=None, opened_at=None):
    existing = references.setdefault(identity, {
        "system_id": system_id, "environment_version": environment_version,
        "call_id": None, "measurements": {},
    })
    if len(references) > MAX_ITEMS:
        raise ValueError("Evaluation runtime archive exceeds its system record-count limit.")
    if (existing["system_id"] != system_id
            or existing["environment_version"] != environment_version
            or (call_id is not None and existing["call_id"] not in (None, call_id))):
        raise ValueError("Referenced runtime system record has inconsistent ownership.")
    if call_id is not None:
        existing["call_id"] = call_id
    if measurement_id is not None:
        existing["measurements"][measurement_id] = opened_at


def _call_rows(db, run_id, limit=None):
    sql = """SELECT c.call_id AS id,c.measurement_id,n.system_id,n.environment_version,c.operation,
        c.created_at,c.updated_at """ + _CALL_SQL + " ORDER BY c.rowid"
    return db.execute(sql, (run_id,)) if limit is None else db.execute(sql + " LIMIT ?", (run_id, limit))


def _call_item(payload, row):
    item = dict(row)
    identity = item["id"]
    del item["environment_version"]
    item["snapshot_json"] = payload.read("evaluation_calls", "call_id", identity, "state_json")
    item["record_ids"] = _record_ids(payload.read("evaluation_calls", "call_id", identity, "record_ids_json"))
    return item


def _calls(db, payload, run_id, references):
    rows = _bounded(_call_rows(db, run_id, MAX_ITEMS + 1))
    items = []
    for row in rows:
        item = _call_item(payload, row)
        for record_id in item["record_ids"]:
            _record_reference(references, record_id, system_id=item["system_id"],
                              environment_version=row["environment_version"], call_id=item["id"])
        items.append(item)
    return items


def _measurement_rows(db, run_id, limit=None):
    # condition_records_json names ConditionCheck computations. The measurement's
    # message references, including sources consumed by those checks, live in record_ids_json.
    sql = """SELECT m.measurement_id,c.system_id,c.environment_version,c.opened_at,
        """ + _EXCLUSIVE_SQL + " AS exclusive " + _MEASUREMENT_SQL
    sql += " AND m.record_ids_json<>'[]' ORDER BY m.rowid"
    return db.execute(sql, (run_id,)) if limit is None else db.execute(sql + " LIMIT ?", (run_id, limit))


def _environment_mode(db, environment):
    _, definition = _read_record(db, environment)
    if definition["kind"] != "Environment":
        raise ValueError("Runtime system connection lacks a fixed Environment.")
    return definition["document"]["spec"]["mode"]


def _measurement_references(db, payload, run_id, references):
    rows = _bounded(_measurement_rows(db, run_id, MAX_ITEMS + 1))
    modes, omitted_links = {}, 0
    for row in rows:
        identity, environment = row["measurement_id"], row["environment_version"]
        if row["exclusive"] and environment not in modes:
            modes[environment] = _environment_mode(db, environment)
        owned = row["exclusive"] and modes[environment] == "create"
        record_ids = _record_ids(payload.read("evaluation_measurements", "measurement_id", identity, "record_ids_json"))
        if owned:
            for record_id in sorted(record_ids):
                _record_reference(references, record_id, system_id=row["system_id"],
                                  environment_version=environment, measurement_id=identity, opened_at=row["opened_at"])
        else:
            omitted_links += len(record_ids)
    return omitted_links


def _system_record(db, payload, identity, reference):
    row = db.execute("""SELECT r.record_id AS id,r.system_id,r.position,r.wall_time,r.message_id,r.sender_id,
            r.sequence,r.payload_type,r.call_id,r.envelope_blob,s.system_id AS stream_system,s.environment_version
            FROM evaluation_message_records r JOIN evaluation_message_streams s ON s.sender_id=r.sender_id
            WHERE r.record_id=?""",
                         (identity,)).fetchone()
    if (row is None or row["system_id"] != reference["system_id"] or row["stream_system"] != row["system_id"]
            or row["environment_version"] != reference["environment_version"]):
        raise ValueError("Referenced runtime record does not belong to its original Environment and system.")
    if reference["call_id"] is not None and row["call_id"] != reference["call_id"]:
        raise ValueError("Referenced runtime record is not attributed to its owning call.")
    for opened_at in reference["measurements"].values():
        if _timestamp(row["wall_time"]) < _timestamp(opened_at):
            raise ValueError("Referenced runtime record predates its dedicated connection.")
    item = dict(row)
    del item["stream_system"], item["environment_version"]
    # A measurement can retain an observed call in its own system, but only
    # a verified owned call is represented as a call attribution.
    item["call_id"] = reference["call_id"]
    item["measurement_ids"] = sorted(reference["measurements"])
    envelope = payload.read("blobs", "id", item["envelope_blob"], "bytes")
    if not isinstance(envelope, bytes):
        raise ValueError("Saved system envelope is not a binary blob.")
    item["envelope_json"] = envelope.decode("utf-8")
    return item


def _system_records(db, payload, references):
    items = [_system_record(db, payload, identity, reference) for identity, reference in references.items()]
    return sorted(items, key=lambda row: (row["system_id"], row["position"]))


def _count(db, sql, parameters):
    return db.execute("SELECT COUNT(*) " + sql, parameters).fetchone()[0]


def snapshot(store, version, run_id, *, include_evidence):
    """Use one read-only transaction for run identity and evidence ownership."""
    with read_database(store) as db:
        run = _run(db, version, run_id)
        if not include_evidence:
            return run, {
                "owned_calls": _count(db, _CALL_SQL, (run_id,)),
                "measurements": _count(db, _MEASUREMENT_SQL, (run_id,)),
            }
        payload = _PayloadReader(db)
        references = {}
        calls = _calls(db, payload, run_id, references)
        executions, shared = _executions(db, payload, run_id)
        omitted_links = _measurement_references(db, payload, run_id, references)
        records = _system_records(db, payload, references)
        return run, {
            "calls": calls, "executions": executions, "system_records": records,
            "omitted": {"shared_executions": shared, "shared_or_connected_measurement_links": omitted_links},
        }


def _bounded_graph(db, roots=None):
    try:
        return _ExecutionGraph(db, roots)
    except _QueryTooLarge as error:
        raise ValueError("Execution ownership exceeds the Evaluation runtime archive graph limit.") from error


def _direct_executions(db, run_id):
    after = 0
    while True:
        rows = db.execute("""SELECT sequence,execution_id FROM evaluation_activity_execution_scope
            WHERE evaluation_run_id=? AND sequence>? ORDER BY sequence LIMIT 128""", (run_id, after)).fetchall()
        if not rows:
            return
        graph = _bounded_graph(db, [row["execution_id"] for row in rows])
        for row in rows:
            identity = row["execution_id"]
            if graph.owners[identity] != {run_id}:
                raise ValueError("Execution ownership index differs from its fixed links.")
            yield row["sequence"], identity, graph.nodes[identity]["rowid"]
        after = rows[-1]["sequence"]


def _execution_plan(db, run_id):
    if db.execute("PRAGMA user_version").fetchone()[0] < 24:
        # Older ledgers have no index. Use the original bounded ownership scan.
        graph = _bounded_graph(db)
        roots = sorted((node["rowid"], identity) for identity, node in graph.nodes.items())
        direct = ()
    else:
        roots = [tuple(row) for row in db.execute("""SELECT sequence,execution_id
            FROM evaluation_activity_execution_scope WHERE evaluation_run_id IS NULL
            ORDER BY sequence LIMIT ?""", (_GRAPH_NODES + 1,))]
        if len(roots) > _GRAPH_NODES:
            raise ValueError("Execution ownership exceeds the Evaluation runtime archive graph limit.")
        graph = _bounded_graph(db, [identity for _, identity in roots])
        direct = _direct_executions(db, run_id)
        for identity, owners in graph.owners.items():
            claim = db.execute("""SELECT evaluation_run_id FROM evaluation_activity_execution_scope
                WHERE execution_id=?""", (identity,)).fetchone()
            if claim is None or (claim[0] is not None and owners != {claim[0]}):
                raise ValueError("Execution ownership index differs from its fixed links.")
    shared = sum(run_id in graph.owners[identity] and graph.owners[identity] != {run_id} for _, identity in roots)
    owned = ((sequence, identity, graph.nodes[identity]["rowid"]) for sequence, identity in roots
             if graph.owners[identity] == {run_id})

    def items():
        # Both streams use the same stable sequence. Keep inherited executions
        # at their recorded position without collecting all direct roots.
        for _, identity, rowid in merge(direct, owned):
            yield _execution_item(db, _PayloadReader(db, MAX_ITEM_BYTES), identity, rowid)

    return items(), shared


class _SourceReferences:
    """Index only the ownership metadata needed to reach and validate each envelope."""

    def __init__(self, db, index):
        self.db, self.index = db, index
        self.total = 0
        index.executescript("""
            CREATE TABLE records (
                id TEXT PRIMARY KEY, system_id TEXT NOT NULL, environment TEXT NOT NULL,
                position INTEGER NOT NULL, call_id TEXT
            ) WITHOUT ROWID;
            CREATE UNIQUE INDEX record_positions ON records(system_id, position);
            CREATE TABLE measurements (
                record_id TEXT NOT NULL, id TEXT NOT NULL, opened_at REAL NOT NULL,
                PRIMARY KEY(record_id, id)
            ) WITHOUT ROWID;
        """)

    def count(self, count):
        self.total += count
        if self.total > MAX_SOURCE_REFERENCES:
            raise ValueError("Evaluation runtime archive exceeds its source reference limit.")

    def add(self, identity, row, *, call_id=None):
        system_id, environment = row["system_id"], row["environment_version"]
        _text(system_id)
        _text(environment, fixed=True)
        existing = self.index.execute(
            "SELECT system_id,environment,call_id FROM records WHERE id=?", (identity,),
        ).fetchone()
        if existing is None:
            origin = self.db.execute(
                "SELECT system_id,position FROM evaluation_message_records WHERE record_id=?", (identity,),
            ).fetchone()
            if origin is None or origin["system_id"] != system_id:
                raise ValueError("Referenced runtime record does not belong to its original Environment and system.")
            self.index.execute("INSERT INTO records VALUES (?,?,?,?,?)",
                               (identity, system_id, environment, origin["position"], call_id))
        elif (existing[:2] != (system_id, environment)
              or (call_id is not None and existing[2] not in (None, call_id))):
            raise ValueError("Referenced runtime system record has inconsistent ownership.")
        if call_id is None:
            measurement = row["measurement_id"]
            _text(measurement)
            self.index.execute("INSERT INTO measurements VALUES (?,?,?)",
                               (identity, measurement, _timestamp(row["opened_at"])))

    def record_items(self):
        for identity, system_id, environment, call_id in self.index.execute(
            "SELECT id,system_id,environment,call_id FROM records ORDER BY system_id,position",
        ):
            rows = _bounded(self.index.execute(
                "SELECT id,opened_at FROM measurements WHERE record_id=? ORDER BY id LIMIT ?",
                (identity, MAX_ITEMS + 1),
            ))
            reference = {"system_id": system_id, "environment_version": environment, "call_id": call_id,
                         "measurements": dict(rows)}
            yield _system_record(self.db, _PayloadReader(self.db, MAX_ITEM_BYTES), identity, reference)


@contextmanager
def sharded_snapshot(store, version, run_id, index):
    """Stream all included evidence from one sealed ownership snapshot."""
    with read_database(store) as db:
        run = _run(db, version, run_id)
        executions, shared = _execution_plan(db, run_id)
        references = _SourceReferences(db, index)
        omitted = {"shared_executions": shared, "shared_or_connected_measurement_links": 0}
        calls_finished = False

        def call_items():
            nonlocal calls_finished
            for row in _call_rows(db, run_id):
                item = _call_item(_PayloadReader(db, 2 * MAX_ITEM_BYTES), row)
                _text(item["id"])
                references.count(len(item["record_ids"]))
                for identity in item["record_ids"]:
                    references.add(identity, row, call_id=item["id"])
                yield item
            calls_finished = True

        def record_items():
            if not calls_finished:
                raise RuntimeError("Consume all archived calls before resolving their system records.")
            mode = lru_cache(maxsize=256)(lambda environment: _environment_mode(db, environment))
            for row in _measurement_rows(db, run_id):
                raw = _PayloadReader(db, MAX_ITEM_BYTES).read(
                    "evaluation_measurements", "measurement_id", row["measurement_id"], "record_ids_json",
                )
                record_ids = _record_ids(raw, limit=MAX_MEASUREMENT_REFERENCES)
                references.count(len(record_ids))
                if row["exclusive"] and mode(row["environment_version"]) == "create":
                    for identity in record_ids:
                        references.add(identity, row)
                else:
                    omitted["shared_or_connected_measurement_links"] += len(record_ids)
            yield from references.record_items()

        yield run, call_items(), record_items(), executions, omitted
