"""Plan the relational facts of one sealed Evaluation in a read-only snapshot.

The returned catalog identifies source rows and their SQL version and blob
references. A future exporter must also resolve typed references inside payloads
and verify the archived bytes.
"""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import json
from types import MappingProxyType

from ._evaluation_activity_queries import _ExecutionGraph, _QueryTooLarge
from ._evaluation_records import _verified_callback_binding
from ._evaluation_requests import _read_request
from ._evaluation_runtime_archive_source import _environment_mode, _run
from ._active_schemas import EXPERIMENT_SCHEMA
from ._experiment_store import encode, read_database
from .definition_store import _read_record


_SCHEMA_VERSION = EXPERIMENT_SCHEMA.version
_MAX_ROWS = 65_536
_MAX_ID_BYTES = 1_024
_MAX_CATALOG_BYTES = 16 * 1024 * 1024
_MAX_REFERENCE_BYTES = 16 * 1024 * 1024
_MAX_REFERENCE_FIELD = 8 * 1024 * 1024
_PREFIX = "evaluation_"

# Derived activity tables are rebuilt from the execution rows. Every other
# Evaluation table must have an explicit rule here or in _DIRECT.
_DIRECT = (
    "candidate_runs", "actors", "budget_reservations", "candidate_selections",
    "computations", "connections", "measurements", "reports", "scores",
    "trial_submissions", "usage_allocations", "wall_time_program_ends", "wall_time_windows",
)
_CTE = """WITH
    selected_runs AS (SELECT value FROM json_each(:runs)),
    actors AS (SELECT run_id FROM evaluation_actors WHERE evaluation_run_id IN selected_runs),
    connections AS (SELECT connection_id,system_id FROM evaluation_connections WHERE evaluation_run_id IN selected_runs),
    measurements AS (SELECT measurement_id FROM evaluation_measurements WHERE evaluation_run_id IN selected_runs),
    submissions AS (SELECT submission_id FROM evaluation_trial_submissions WHERE evaluation_run_id IN selected_runs),
    calls AS (SELECT call_id FROM evaluation_calls
        WHERE measurement_id IN measurements OR actor_run_id IN actors),
    systems AS (SELECT DISTINCT system_id FROM connections),
    streams AS (SELECT sender_id FROM evaluation_message_streams
        WHERE system_id IN systems OR registration_connection_id IN (SELECT connection_id FROM connections)),
    records AS (SELECT record_id FROM evaluation_message_records
        WHERE system_id IN systems OR sender_id IN streams OR call_id IN calls)
"""
_SCOPES = {
    **{name: "evaluation_run_id IN selected_runs" for name in _DIRECT},
    "runs": "id IN selected_runs",
    "requests": """evaluation_run_id IN selected_runs OR actor_run_id IN actors
        OR connection_id IN (SELECT connection_id FROM connections)
        OR parent_journal_id IN (SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id IN selected_runs)""",
    "systems": "system_id IN systems",
    "message_streams": "sender_id IN streams",
    "message_records": "record_id IN records",
    "system_requests": "system_id IN systems OR original_record_id IN records",
    "calls": "call_id IN calls",
    "control_assignments": "measurement_id IN measurements OR actor_run_id IN actors",
    "reply_handles": "measurement_id IN measurements OR actor_run_id IN actors OR system_id IN systems",
    "execution_uses": "measurement_id IN measurements",
    "evidence_issues": "evaluation_run_id IN selected_runs OR system_id IN systems OR sender_id IN streams",
    "trial_completions": "submission_id IN submissions",
    "trial_feedback_attempts": "submission_id IN submissions",
    "generator_publications": "actor_run_id IN actors",
    "generator_finishes": "actor_run_id IN actors",
    "program_messages": "actor_run_id IN actors",
    "callback_stream_connections": """connection_id IN (SELECT connection_id FROM connections)
        OR sender_id IN streams""",
    "callback_poll_proofs": """connection_id IN (SELECT connection_id FROM connections)
        OR poll_journal_id IN (SELECT journal_id FROM evaluation_requests WHERE evaluation_run_id IN selected_runs)""",
    "callback_prefix_records": """connection_id IN (SELECT connection_id FROM connections)
        OR record_id IN records""",
    "callback_source_associations": """connection_id IN (SELECT connection_id FROM connections)
        OR record_id IN records""",
    "callback_source_event_ids": """connection_id IN (SELECT connection_id FROM connections)
        OR record_id IN records""",
    "callback_source_originals": """EXISTS (SELECT 1 FROM evaluation_callback_source_associations AS association
        WHERE (association.connection_id IN (SELECT connection_id FROM connections)
               OR association.record_id IN records)
        AND association.provider_id=source.provider_id AND association.source_id=source.source_id)""",
}
_WITHOUT_ROWID = {
    "callback_prefix_records", "callback_source_associations", "callback_source_event_ids",
    "callback_source_originals", "execution_uses",
}
_CHECK_COLUMNS = {
    "callback_poll_proofs": ("poll_journal_id", "connection_id"),
    "callback_prefix_records": ("connection_id", "record_id"),
    "callback_source_associations": ("connection_id", "record_id", "position"),
    "callback_source_event_ids": ("connection_id", "record_id", "position"),
    "calls": ("measurement_id",),
    "connections": ("system_id", "open_journal_id", "environment_version", "disconnected_at IS NOT NULL",
                    "termination_confirmed_at IS NOT NULL"),
    "evidence_issues": ("evaluation_run_id", "system_id", "sender_id"),
    "message_records": ("system_id", "sender_id", "call_id", "position"),
    "message_streams": ("registration_connection_id", "system_id", "environment_version"),
    "measurements": ("connection_id",),
    "reports": ("finished_at IS NOT NULL",),
    "requests": ("evaluation_run_id", "connection_id", "channel", "method"),
    "runs": ("report_revision",),
    "system_requests": ("system_id", "original_record_id"),
}
_STATE_COLUMNS = {field for fields in _CHECK_COLUMNS.values() for field in fields if " " in field}


@dataclass(frozen=True)
class TableSelection:
    key_columns: tuple
    keys: tuple


@dataclass(frozen=True)
class LedgerSelection:
    evaluation_version: str
    evaluation_run_id: str
    tables: MappingProxyType
    version_roots: tuple
    blob_roots: tuple


@dataclass(frozen=True)
class SharedLedgerSelection:
    runs: tuple
    tables: MappingProxyType
    version_roots: tuple
    blob_roots: tuple


def _layout(db, table):
    columns = db.execute(f"PRAGMA table_info({table})")
    primary_key = tuple(column[1] for column in sorted(columns, key=lambda item: item[5]) if column[5])
    grouped = defaultdict(list)
    for row in db.execute(f"PRAGMA foreign_key_list({table})"):
        grouped[row[0]].append((row[1], row[2], row[3], row[4]))
    edges = []
    for group in grouped.values():
        ordered = sorted(group)
        edges.append((tuple(item[2] for item in ordered), ordered[0][1], tuple(item[3] for item in ordered)))
    return primary_key, tuple(edges)


def _projection(column):
    if column in _STATE_COLUMNS:
        return column
    return (f"CASE WHEN typeof(source.{column})='text' AND length(CAST(source.{column} AS BLOB))>{_MAX_ID_BYTES} "
            f"THEN X'' ELSE source.{column} END")


def _scan(db, run_ids):
    rows, layouts = {}, {}
    rows_remaining, bytes_remaining = _MAX_ROWS, _MAX_CATALOG_BYTES
    scopes = {**_SCOPES, "executions": None, "usage": None}
    executions = _owned_executions(db, run_ids)
    arguments = {"runs": encode(run_ids), "executions": encode(list(executions))}
    for name, where in scopes.items():
        table = _PREFIX + name
        primary_key, edges = layouts[name] = _layout(db, table)
        columns = tuple(dict.fromkeys((*primary_key, *_CHECK_COLUMNS.get(name, ()),
                                      *(column for source, _, _ in edges for column in source))))
        select = f"SELECT {','.join(map(_projection, columns))} FROM {table} AS source"
        order = ",".join(primary_key) if name in _WITHOUT_ROWID else "rowid"
        if where is None:
            # Execution ownership has no dedicated foreign key. The bounded
            # graph gives an explicit sorted identity list for these two scans.
            match = "execution_id" if name == "executions" else "first_reporting_execution_id"
            select += f" WHERE {match} IN (SELECT value FROM json_each(:executions))"
        else:
            select = _CTE + select + f" WHERE {where}"
        found = {}
        for values in db.execute(select + f" ORDER BY {order} LIMIT :limit",
                                 {**arguments, "limit": rows_remaining + 1}):
            for value in values:
                if type(value) not in (str, int, type(None)):
                    raise ValueError("Invalid or oversized Evaluation ledger identity.")
                bytes_remaining -= len(value.encode("utf-8")) if isinstance(value, str) else 8
            rows_remaining -= 1
            if rows_remaining < 0 or bytes_remaining < 0:
                raise ValueError("Evaluation ledger exceeds the source catalog limit.")
            data = dict(zip(columns, values))
            key = tuple(data[column] for column in primary_key)
            if None in key or key in found:
                raise ValueError("Evaluation ledger has an invalid or repeated primary key.")
            found[key] = data
        rows[name] = found
    return rows, layouts, executions


def _owned_executions(db, run_ids):
    try:
        graph = _ExecutionGraph(db)
    except _QueryTooLarge as error:
        raise ValueError("Evaluation ledger exceeds the execution ownership graph limit.") from error
    owned = {}
    for identity, owners in graph.owners.items():
        if not owners.intersection(run_ids):
            continue
        if len(owners) != 1:
            raise ValueError("Evaluation ledger references a shared execution.")
        if any(graph.owners[target] != owners for target in graph.nodes[identity]["edges"]):
            raise ValueError("Evaluation ledger references an execution with ambiguous ownership.")
        owned[identity] = next(iter(owners))
    return owned


def _foreign_keys(db, rows, layouts):
    roots = {"versions": set(), "blobs": set()}
    indexes = {}
    for name, (_, edges) in layouts.items():
        for columns, target, target_columns in edges:
            references = {tuple(row[column] for column in columns) for row in rows[name].values()
                          if all(row[column] is not None for column in columns)}
            if target in roots:
                roots[target].update(reference[0] for reference in references)
                continue
            marker = target, target_columns
            if marker not in indexes:
                indexes[marker] = {tuple(row[column] for column in target_columns)
                                   for row in rows[target.removeprefix(_PREFIX)].values()}
            if references - indexes[marker]:
                raise ValueError(f"Evaluation ledger {name} references missing or foreign {target} facts.")
    for table, refs in roots.items():
        for ref in refs:
            if db.execute(f"SELECT 1 FROM {table} WHERE id=?", (ref,)).fetchone() is None:
                raise ValueError(f"Evaluation ledger references missing {table} content.")
    return tuple(sorted(roots["versions"])), tuple(sorted(roots["blobs"]))


_REFERENCE_ARRAYS = (
    ("measurements", "condition_records_json", None, "computations", None),
    ("measurements", "record_ids_json", None, "message_records", None),
    ("calls", "record_ids_json", None, "message_records", None),
    ("calls", "execution_ids_json", None, "executions", None),
    ("scores", "measurement_ids_json", None, "measurements", None),
    ("usage", "usage_json", "record_ids", "message_records", None),
    ("executions", "result_json", "usage", "usage", "cost_id"),
)


def _verify_references(db, rows, layouts, owners=None):
    """Check typed ID lists in addition to the schema's relational edges."""
    remaining = _MAX_REFERENCE_BYTES
    for name, column, member, target, item_key in _REFERENCE_ARRAYS:
        primary_key, _ = layouts[name]
        predicate = " AND ".join(f"{field}=?" for field in primary_key)
        for identity, owner in rows[name].items():
            field = column if member is None else f"json_extract({column},'$.{member}')"
            size, raw = db.execute(
                f"""SELECT length(CAST({field} AS BLOB)),
                     CASE WHEN length(CAST({field} AS BLOB))<=? THEN {field} END
                     FROM {_PREFIX}{name} WHERE {predicate}""",
                (min(remaining, _MAX_REFERENCE_FIELD), *identity),
            ).fetchone()
            if size is not None and raw is None:
                raise ValueError("Evaluation ledger exceeds the source reference size limit.")
            try:
                references = json.loads(raw)
            except (ValueError, TypeError, RecursionError) as error:
                raise ValueError(f"Invalid Evaluation ledger {name}.{column} references.") from error
            if not isinstance(references, list):
                raise ValueError(f"Invalid Evaluation ledger {name}.{column} references.")
            remaining -= size
            for item in references:
                ref = item.get(item_key) if item_key is not None and isinstance(item, dict) else item
                if not isinstance(ref, str) or (item_key is not None and not isinstance(item, dict)):
                    raise ValueError(f"Invalid Evaluation ledger {name}.{column} reference.")
                referenced = rows[target].get((ref,))
                if referenced is None:
                    raise ValueError(f"Evaluation ledger {name}.{column} references a missing or foreign fact.")
                if (owners is not None and name in owners and target in owners
                        and owners[name][identity] != owners[target][(ref,)]):
                    raise ValueError(f"Evaluation ledger {name}.{column} references a foreign run.")
                if target == "message_records" and name == "calls" and referenced["call_id"] != identity[0]:
                    raise ValueError("Evaluation ledger call references a record attributed to another call.")
                if target == "message_records" and name == "measurements":
                    system = rows["connections"][(owner["connection_id"],)]["system_id"]
                    if referenced["system_id"] != system:
                        raise ValueError("Evaluation ledger measurement references a record on another system.")


def _verify_scope(db, rows, run_ids):
    def saved(table, identity):
        return rows[table][(identity,)]

    other_connection = db.execute(_CTE + """SELECT 1 FROM evaluation_connections
        WHERE system_id IN systems AND evaluation_run_id NOT IN selected_runs LIMIT 1""",
        {"runs": encode(run_ids)}).fetchone()
    if other_connection is not None:
        raise ValueError("Evaluation ledger references a shared system.")

    for row in rows["requests"].values():
        if row["evaluation_run_id"] not in run_ids:
            raise ValueError("Evaluation ledger request has foreign or ambiguous ownership.")
    for row in rows["evidence_issues"].values():
        if row["evaluation_run_id"] is not None and row["evaluation_run_id"] not in run_ids:
            raise ValueError("Evaluation ledger evidence issue has foreign ownership.")
        if row["system_id"] is not None and row["sender_id"] is not None:
            if saved("message_streams", row["sender_id"])["system_id"] != row["system_id"]:
                raise ValueError("Evaluation ledger evidence issue has inconsistent system attribution.")

    modes = {}
    for row in rows["connections"].values():
        environment = row["environment_version"]
        if environment not in modes:
            modes[environment] = _environment_mode(db, environment)
        if len(run_ids) == 1 and (modes[environment] != "create" or not all(row[field] for field in
                ("disconnected_at IS NOT NULL", "termination_confirmed_at IS NOT NULL"))):
            raise ValueError("Evaluation ledger system requires a created and confirmed terminated connection.")
        request = saved("requests", row["open_journal_id"])
        if (request["channel"], request["method"]) != ("adapter", "open"):
            raise ValueError("Evaluation ledger connection lacks its original open journal.")

    for row in rows["message_streams"].values():
        connection = saved("connections", row["registration_connection_id"])
        if any(row[field] != connection[field] for field in ("system_id", "environment_version")):
            raise ValueError("Evaluation ledger stream differs from its original connection.")
    for row in rows["message_records"].values():
        if row["system_id"] != saved("message_streams", row["sender_id"])["system_id"]:
            raise ValueError("Evaluation ledger record differs from its original stream.")
        if row["call_id"] is not None:
            call = rows["calls"].get((row["call_id"],))
            if call is None:
                raise ValueError("Evaluation ledger record references a foreign or missing call.")
            measurement = saved("measurements", call["measurement_id"])
            if row["system_id"] != saved("connections", measurement["connection_id"])["system_id"]:
                raise ValueError("Evaluation ledger call record is on another system.")

    for row in rows["callback_poll_proofs"].values():
        request = saved("requests", row["poll_journal_id"])
        if (request["channel"], request["method"], request["connection_id"]) != (
                "adapter", "poll", row["connection_id"]):
            raise ValueError("Evaluation ledger callback proof differs from its original poll.")
    for table in ("callback_prefix_records", "callback_source_associations", "callback_source_event_ids",
                  "system_requests"):
        for row in rows[table].values():
            if table == "system_requests":
                system, record = row["system_id"], row["original_record_id"]
            else:
                system, record = saved("connections", row["connection_id"])["system_id"], row["record_id"]
            original = saved("message_records", record)
            if original["system_id"] != system or row.get("position", original["position"]) != original["position"]:
                raise ValueError(f"Evaluation ledger {table} differs from its original system record.")
    for row in rows["callback_stream_connections"].values():
        if saved("message_streams", row["sender_id"])["system_id"] != (
                saved("connections", row["connection_id"])["system_id"]):
            raise ValueError("Evaluation ledger callback stream differs from its original system.")
    for run_id in run_ids:
        revisions = {key: row for key, row in rows["reports"].items() if key[0] == run_id}
        latest = saved("runs", run_id)["report_revision"]
        if (latest < 1 or latest != len(revisions) or any((run_id, index) not in revisions
                for index in range(1, latest + 1)) or not all(row["finished_at IS NOT NULL"] for row in revisions.values())):
            raise ValueError("Evaluation ledger is missing a completed report revision.")


def _shared_owners(rows, layouts, executions):
    """Verify run-private foreign keys even when both runs are selected."""
    owners = {"runs": {key: key[0] for key in rows["runs"]},
              "executions": {key: executions[key[0]] for key in rows["executions"]}}
    for name in (*_DIRECT, "requests"):
        owners[name] = {key: row["evaluation_run_id"] for key, row in rows[name].items()}
    inherited = {
        "calls": ("measurements", "measurement_id"),
        "control_assignments": ("measurements", "measurement_id"),
        "reply_handles": ("measurements", "measurement_id"),
        "execution_uses": ("measurements", "measurement_id"),
        "trial_completions": ("trial_submissions", "submission_id"),
        "trial_feedback_attempts": ("trial_submissions", "submission_id"),
        "generator_publications": ("actors", "actor_run_id"),
        "generator_finishes": ("actors", "actor_run_id"),
        "program_messages": ("actors", "actor_run_id"),
        "usage": ("executions", "first_reporting_execution_id"),
        **{name: ("connections", "connection_id") for name in (
            "callback_stream_connections", "callback_poll_proofs", "callback_prefix_records",
            "callback_source_associations", "callback_source_event_ids")},
    }
    for name, (parent, field) in inherited.items():
        owners[name] = {key: owners[parent][(row[field],)] for key, row in rows[name].items()}
    for name, owner_map in owners.items():
        for columns, target, target_columns in layouts[name][1]:
            target = target.removeprefix(_PREFIX)
            if target not in owners:
                continue
            index = {tuple(row[column] for column in target_columns): owners[target][key]
                     for key, row in rows[target].items()}
            for key, row in rows[name].items():
                reference = tuple(row[column] for column in columns)
                if None not in reference and index[reference] != owner_map[key]:
                    raise ValueError(f"Evaluation ledger {name} references a foreign run in {target}.")
    return owners


def _shared_callback_request(db, journal_id):
    size = db.execute("""SELECT length(CAST(progress_json AS BLOB))
         +COALESCE(length(CAST(terminal_json AS BLOB)),0)
         +COALESCE(length(CAST(unconfirmed_json AS BLOB)),0)+length(blobs.bytes)
         +length(CAST(scope_id AS BLOB))+length(CAST(request_id AS BLOB))
         +COALESCE(length(CAST(step_key AS BLOB)),0)+length(CAST(content_digest AS BLOB))
         FROM evaluation_requests JOIN blobs ON blobs.id=params_blob WHERE journal_id=?""", (journal_id,)).fetchone()
    if size is None or size[0] > _MAX_REFERENCE_FIELD:
        raise ValueError("Evaluation ledger Callback journal exceeds its evidence size limit or is missing.")
    return _read_request(db, journal_id)


def _shared_callback(db, rows, run_ids):
    if len(rows["systems"]) != 1 or len(rows["connections"]) != 2:
        raise ValueError("Shared ledger requires exactly two runs connected to one closed Callback system.")
    connections = []
    for key, row in rows["connections"].items():
        identity = key[0]
        if db.execute("""SELECT length(CAST(resolution_json AS BLOB))
            +length(CAST(session_json AS BLOB))+length(CAST(events_json AS BLOB))
            FROM evaluation_connections WHERE connection_id=?""", (identity,)).fetchone()[0] > _MAX_REFERENCE_FIELD:
            raise ValueError("Evaluation ledger connection exceeds its evidence size limit.")
        connection = db.execute("""SELECT connection_id,evaluation_run_id,environment_version,system_id,
            open_journal_id,resolution_json,session_json,events_json,opened_at,disconnected_at,termination_confirmed_at
            FROM evaluation_connections WHERE connection_id=?""", (identity,)).fetchone()
        _, definition = _read_record(db, row["environment_version"])
        connections.append((connection, definition["document"]["spec"]))
    created = [(connection, environment) for connection, environment in connections if environment["mode"] == "create"]
    connected = [(connection, environment) for connection, environment in connections if environment["mode"] == "connect"]
    if len(created) != 1 or len(connected) != 1:
        raise ValueError("Shared ledger requires one locally created system and one peer connection.")
    creator, creator_env = created[0]
    peer, peer_env = connected[0]
    if ({creator["evaluation_run_id"], peer["evaluation_run_id"]} != set(run_ids)
            or creator["termination_confirmed_at"] is None or creator["disconnected_at"] is None
            or peer["disconnected_at"] is None or peer["termination_confirmed_at"] is not None
            or not creator["opened_at"] <= peer["opened_at"] <= peer["disconnected_at"] <= creator["termination_confirmed_at"]
            or creator["disconnected_at"] < creator["opened_at"]):
        raise ValueError("Shared ledger requires a disconnected peer and confirmed created-system termination.")
    system = db.execute("SELECT system_id,coordinator_id,clock_mode FROM evaluation_systems WHERE system_id=?",
                        (creator["system_id"],)).fetchone()
    expected_binding = None
    for connection, environment in (created[0], connected[0]):
        request = _shared_callback_request(db, connection["open_journal_id"])
        binding = _verified_callback_binding(request)
        resolution = json.loads(connection["resolution_json"])
        session = json.loads(connection["session_json"])
        params = request["params"]
        if (not isinstance(session, dict) or not isinstance(params, dict)
                or set(params) != {"mode", "config", "initial", "events"}
                or not isinstance(params["events"], list)
                or binding != resolution or request["channel"] != "adapter" or request["method"] != "open"
                or request["evaluation_run_id"] != connection["evaluation_run_id"]
                or request["environment_version"] != connection["environment_version"]
                or request["terminal"]["outcome"] != "ok" or request["terminal"]["value"] != session
                or any(session.get(field) != connection[field] for field in ("connection_id", "system_id"))
                or any(session.get(field) != system[field] for field in ("coordinator_id", "clock_mode"))
                or params["mode"] != environment["mode"] or params["config"] != environment["config"]
                or params["events"] != json.loads(connection["events_json"])):
            raise ValueError("Shared ledger connection differs from its authenticated Callback open receipt.")
        if expected_binding is None:
            expected_binding = binding
            if binding["deployment"].get("environment_version") != creator["environment_version"]:
                raise ValueError("Shared ledger Callback deployment differs from its creator Environment.")
        elif (binding != expected_binding or params["config"] != {"system_id": system["system_id"]}
                or params["initial"] is not None or peer_env["environment_interface"] != creator_env["environment_interface"]
                or set(params["events"]) != set(json.loads(creator["events_json"]))):
            raise ValueError("Shared ledger peer differs from the original Callback deployment.")
        closes = db.execute("""SELECT journal_id FROM evaluation_requests
            WHERE channel='adapter' AND method='close' AND connection_id=?
            AND json_extract(terminal_json,'$.outcome')='ok' LIMIT 2""", (connection["connection_id"],)).fetchall()
        if len(closes) != 1:
            raise ValueError("Shared ledger requires an original confirmed Callback close journal for each connection.")
        close = _shared_callback_request(db, closes[0][0])
        created_system = environment["mode"] == "create"
        if (_verified_callback_binding(close) != binding
                or close["environment_version"] != connection["environment_version"]
                or close["evaluation_run_id"] != connection["evaluation_run_id"]
                or close["params"] != {"connection_id": connection["connection_id"],
                                       "action": "terminate" if created_system else "disconnect"}
                or close["terminal"]["value"] != {"disconnected": True, "terminated": created_system}
                or close["terminal_at"] > connection["disconnected_at"]
                or (created_system and close["terminal_at"] > connection["termination_confirmed_at"])):
            raise ValueError("Shared ledger connection differs from its authenticated Callback close receipt.")


@contextmanager
def shared_ledger_snapshot(store, runs):
    """Yield the bounded, complete facts of two explicitly selected sealed runs."""
    with read_database(store) as db:
        yield db, _shared_selection(db, runs)


def _shared_selection(db, runs):
    if db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
        raise ValueError(f"Evaluation ledger inventory requires experiment schema {_SCHEMA_VERSION}.")
    if (not isinstance(runs, (list, tuple)) or len(runs) != 2
            or any(not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in runs)):
        raise ValueError("Shared ledger requires exactly two explicit Evaluation (version, run) pairs.")
    for version, run_id in runs:
        _run(db, version, run_id)
    runs = tuple(sorted(tuple(pair) for pair in runs))
    run_ids = tuple(run_id for _, run_id in runs)
    if len(set(run_ids)) != 2:
        raise ValueError("Shared ledger requires two distinct Evaluation runs.")
    rows, layouts, executions = _scan(db, run_ids)
    versions, blobs = _foreign_keys(db, rows, layouts)
    _verify_scope(db, rows, run_ids)
    _shared_callback(db, rows, run_ids)
    owners = _shared_owners(rows, layouts, executions)
    _verify_references(db, rows, layouts, owners)
    tables = MappingProxyType({_PREFIX + name: TableSelection(layouts[name][0], tuple(records))
                               for name, records in rows.items()})
    return SharedLedgerSelection(runs, tables, versions, blobs)


@contextmanager
def ledger_snapshot(store, evaluation_version, evaluation_run_id):
    """Yield a read-only connection and bounded keys valid in that transaction."""
    with read_database(store) as db:
        yield db, _selection(db, evaluation_version, evaluation_run_id)


def _selection(db, evaluation_version, evaluation_run_id):
    if db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
        raise ValueError(f"Evaluation ledger inventory requires experiment schema {_SCHEMA_VERSION}.")
    _run(db, evaluation_version, evaluation_run_id)
    rows, layouts, _ = _scan(db, (evaluation_run_id,))
    versions, blobs = _foreign_keys(db, rows, layouts)
    _verify_scope(db, rows, (evaluation_run_id,))
    _verify_references(db, rows, layouts)
    tables = MappingProxyType({_PREFIX + name: TableSelection(layouts[name][0], tuple(records))
                               for name, records in rows.items()})
    return LedgerSelection(evaluation_version, evaluation_run_id, tables, versions, blobs)
