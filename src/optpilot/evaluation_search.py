"""Bounded, read-only author inspection of CandidateGenerator search records.

Saved trial state, frozen completion scores, generator feedback and organizer
selection remain separate. This is an author query, not a runtime service or
an authorization API for participant programs. No program is executed.
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import json
import math
import re
import sqlite3

from ._content_identity import BlobRef, request_digest
from ._experiment_store import read_database
from .definition_store import _read_record

_METADATA_BYTES = 4096
_DETAIL_BYTES = 65536
_DEFINITION_BYTES = 256 * 1024
_QUERY_BYTES = 4 * 1024 * 1024
_ARRAY_ITEMS = 100
_SQL_STEPS = 2000000
_VERSION = re.compile(r"v-[0-9a-f]{64}\Z")
_TABLES = {"generator": "evaluation_actors", "trial": "evaluation_trial_submissions",
           "selection": "evaluation_candidate_selections"}
_IDS = {"generator": "run_id", "trial": "submission_id", "selection": "selection_id"}


class _QueryTooLarge(Exception):
    pass


class _DetailTooLarge(Exception):
    pass


def _text(value, label="identity"):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError(f"{label} must be a nonempty string without NUL.")
    try:
        if len(value.encode("utf-8")) > _METADATA_BYTES:
            raise ValueError(f"{label} exceeds the metadata byte limit.")
    except UnicodeError as error:
        raise ValueError(f"{label} must be valid UTF-8.") from error
    return value


def _stored_text(value):
    try:
        return _text(value)
    except ValueError as error:
        if isinstance(value, str) and len(value.encode("utf-8")) > _METADATA_BYTES:
            raise _QueryTooLarge from error
        raise


def _time(value, nullable=False):
    if value is None and nullable:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 2**53 - 1:
        raise ValueError("Invalid saved search timestamp.")
    return value


def _arguments(version, run, participant=None, kind=None):
    _text(version, "evaluation_version")
    if not _VERSION.fullmatch(version):
        raise ValueError("Expected a fixed Evaluation version.")
    scope = {"evaluation_version": version, "evaluation_run_id": _text(run, "evaluation_run_id")}
    if participant is not None:
        scope["participant"] = _text(participant, "participant")
    if kind is not None:
        if not isinstance(kind, str) or kind not in _TABLES:
            raise ValueError("kind must be generator, trial or selection.")
        scope["kind"] = kind
    return scope


def _parse(raw):
    def pairs(items):
        value = {}
        for key, child in items:
            if key in value:
                raise ValueError("Duplicate key in saved search JSON.")
            value[key] = child
        return value
    def constant(_):
        raise ValueError("Invalid saved search number.")
    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant, parse_float=Decimal)
        pending, nodes = [(value, 0)], 0
        while pending:
            child, depth = pending.pop()
            nodes += 1
            if nodes > 10000 or depth > 64:
                raise _DetailTooLarge
            if isinstance(child, Decimal) and not child.is_finite():
                raise ValueError("Invalid saved search number.")
            if isinstance(child, dict):
                pending.extend((item, depth + 1) for item in child.values())
            elif isinstance(child, list):
                pending.extend((item, depth + 1) for item in child)
        return value
    except (TypeError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid saved search JSON.") from error


def _raw(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _same(left, right):
    """JSON equality without bool/int or rounded-decimal equivalence."""
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, (int, Decimal)) and isinstance(right, (int, Decimal)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


class _Reader:
    def __init__(self, db):
        self.db = db
        self.remaining = _QUERY_BYTES
        self.definitions = {}

    def charge(self, size, maximum=_QUERY_BYTES, detail=False):
        if size > maximum:
            raise _DetailTooLarge if detail else _QueryTooLarge
        self.remaining -= size
        if self.remaining < 0:
            raise _QueryTooLarge

    def definition(self, ref, kind=None):
        if not isinstance(ref, str) or not _VERSION.fullmatch(ref):
            raise ValueError("Expected a fixed search definition reference.")
        if ref not in self.definitions:
            row = self.db.execute("SELECT length(CAST(spec AS BLOB)) FROM versions WHERE id=?", (ref,)).fetchone()
            if row is None:
                raise ValueError("Unknown search definition.")
            self.charge(row[0], _DEFINITION_BYTES)
            self.definitions[ref] = _read_record(self.db, ref)[1]["document"]
        document = self.definitions[ref]
        if kind is not None and document["kind"] != kind:
            raise ValueError("Search definition has the wrong kind.")
        return document

    def blob(self, ref, maximum=_DETAIL_BYTES):
        BlobRef.parse(ref)
        row = self.db.execute("SELECT length(bytes) FROM blobs WHERE id=?", (ref,)).fetchone()
        if row is None:
            raise ValueError("Missing saved search evidence.")
        self.charge(row[0], maximum, detail=True)
        content = bytes(self.db.execute("SELECT bytes FROM blobs WHERE id=?", (ref,)).fetchone()[0])
        if str(BlobRef.from_bytes(content)) != ref:
            raise ValueError("Search evidence identity mismatch.")
        try:
            raw = content.decode("utf-8")
        except UnicodeError as error:
            raise ValueError("Invalid saved search evidence UTF-8.") from error
        return raw, _parse(raw)

    def columns(self, table, columns, rowid, *, detail=False):
        sizes = "+".join(f"COALESCE(length(CAST({name} AS BLOB)),0)" for name in columns)
        row = self.db.execute(f"SELECT {sizes} FROM {table} WHERE rowid=?", (rowid,)).fetchone()
        if row is None:
            raise ValueError("Unknown search record.")
        self.charge(row[0], _DETAIL_BYTES, detail=detail)
        return self.db.execute(f"SELECT {','.join(columns)} FROM {table} WHERE rowid=?", (rowid,)).fetchone()

    def rows(self, sql, parameters, *, maximum=_ARRAY_ITEMS, detail=True):
        # Inspect lengths in SQLite before materializing authored text cells.
        # All SQL and column names here are fixed by this module.
        columns = [item[0] for item in self.db.execute(sql + " LIMIT 0", parameters).description]
        sizes = "+".join(f'COALESCE(length(CAST("{name}" AS BLOB)),0)' for name in columns)
        size, count = self.db.execute(
            f"SELECT COALESCE(SUM({sizes}),0),COUNT(*) FROM ({sql} LIMIT ?)",
            (*parameters, maximum + 1),
        ).fetchone()
        if count > maximum:
            raise _DetailTooLarge if detail else _QueryTooLarge
        self.charge(size, _DETAIL_BYTES, detail=detail)
        return self.db.execute(sql + " LIMIT ?", (*parameters, maximum)).fetchall()

    def one(self, sql, parameters, *, detail=False):
        rows = self.rows(sql, parameters, maximum=1, detail=detail)
        return rows[0] if rows else None


@contextmanager
def _reader(store):
    with read_database(store) as db:
        calls = 0
        def progress():
            nonlocal calls
            calls += 1
            return calls * 1000 > _SQL_STEPS
        db.set_progress_handler(progress, 1000)
        try:
            yield _Reader(db)
        except sqlite3.OperationalError as error:
            if "interrupted" in str(error).lower():
                raise _QueryTooLarge from error
            raise
        finally:
            db.set_progress_handler(None, 0)


def _scope(reader, version, run, participant=None):
    document = reader.definition(version, "Evaluation")
    if reader.db.execute("SELECT 1 FROM evaluation_runs WHERE id=? AND evaluation_version=?", (run, version)).fetchone() is None:
        raise ValueError("Unknown Evaluation run for this fixed version.")
    participants = document["spec"]["participants"]
    if participant is None:
        if len(participants) > _ARRAY_ITEMS:
            raise _QueryTooLarge
        return [{"participant": _stored_text(name), "generator_version": ref}
                for name, ref in participants.items()
                if reader.definition(ref)["kind"] == "CandidateGenerator"]
    ref = participants.get(participant)
    if ref is None:
        raise ValueError("Unknown search participant for this Evaluation.")
    reader.definition(ref, "CandidateGenerator")
    return ref


def _condition(kind):
    return "evaluation_run_id=? AND participant=?" + (" AND role='generator'" if kind == "generator" else "")


def _journal(reader, identity, run, actor, method, *, params=False):
    row = reader.one("""SELECT channel,scope_id,evaluation_run_id,actor_run_id,method,
        environment_version,connection_id,parent_journal_id,step_key,params_blob
        FROM evaluation_requests WHERE journal_id=?""", (identity,))
    if (row is None or row["channel"] != "service" or row["scope_id"] != actor
            or row["evaluation_run_id"] != run or row["actor_run_id"] != actor or row["method"] != method
            or any(row[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))):
        raise ValueError("Search record request scope is inconsistent.")
    return reader.blob(row["params_blob"])[1] if params else None


def _actor(reader, identity, run, participant, generator):
    row = reader.one("""SELECT rowid,run_id,evaluation_run_id,role,managed,participant,definition_version,
        definition_pointer,candidate_run_id,binding,measurement_id,prepare_index,admitted_at,activity_ended_at,
        length(CAST(finished_candidates_json AS BLOB)) AS final_size FROM evaluation_actors WHERE run_id=?""", (identity,))
    if (row is None or row["evaluation_run_id"] != run or row["participant"] != participant
            or row["role"] != "generator" or row["managed"] != 0 or row["definition_version"] != generator
            or row["definition_pointer"] != "/spec/program"
            or any(row[key] is not None for key in ("candidate_run_id", "binding", "measurement_id", "prepare_index"))):
        raise ValueError("Search Generator identity is inconsistent.")
    _stored_text(identity)
    return row


def _procedure(reader, run):
    row = reader.one("""SELECT a.run_id FROM evaluation_runs r JOIN evaluation_actors a ON a.run_id=r.procedure_run_id
        WHERE r.id=? AND a.evaluation_run_id=r.id AND a.role='procedure' AND a.managed=0""", (run,))
    if row is None:
        raise ValueError("Search record lacks its Evaluation procedure.")
    return row[0]


def _metadata(reader, scope, generator, rowid):
    db, kind = reader.db, scope["kind"]
    run, participant = scope["evaluation_run_id"], scope["participant"]
    columns = {"generator": ("run_id",), "trial": ("submission_id", "actor_run_id", "candidate_version", "instance_version", "service_journal_id"),
               "selection": ("selection_id", "candidate_version", "service_journal_id")}[kind]
    row = reader.columns(_TABLES[kind], columns, rowid)
    identity = _stored_text(row[_IDS[kind]])
    item = {"kind": kind, "id": identity, "participant": participant}
    if kind == "generator":
        actor = _actor(reader, identity, run, participant, generator)
        state_raw = reader.columns("evaluation_actors", ("state_json",), rowid)[0]
        state_value = _parse(state_raw) if state_raw is not None else None
        if state_value is not None and (not isinstance(state_value, dict)
                or set(state_value) - {"status", "uncertainty", "execution_ids", "candidates"}):
            raise ValueError("Saved Generator state has invalid fields.")
        state = state_value.get("status") if state_value is not None else None
        finish = reader.one("SELECT service_journal_id,finished_at FROM evaluation_generator_finishes WHERE actor_run_id=?", (identity,))
        if (finish is None) != (actor["final_size"] is None):
            raise ValueError("Generator finish receipt and candidate list disagree.")
        if finish:
            _journal(reader, finish[0], run, identity, "finish")
        return {**item, "generator_version": generator, "status": _stored_text(state) if state is not None else None,
                "admitted_at": _time(actor["admitted_at"]), "activity_ended_at": _time(actor["activity_ended_at"], True),
                "finished_at": _time(finish[1]) if finish else None}
    reader.definition(row["candidate_version"], "Candidate")
    if kind == "selection":
        _journal(reader, row["service_journal_id"], run, _procedure(reader, run), "select_candidate")
        selected_at = db.execute("SELECT selected_at FROM evaluation_candidate_selections WHERE rowid=?", (rowid,)).fetchone()[0]
        return {**item, "candidate_version": row["candidate_version"], "selected_at": _time(selected_at)}
    _actor(reader, row["actor_run_id"], run, participant, generator)
    reader.definition(row["instance_version"], "TaskInstance")
    _journal(reader, row["service_journal_id"], run, row["actor_run_id"], "submit_trial")
    state = reader.columns("evaluation_trial_submissions", ("accepted_at", "abandoned_at", "current_result_json"), rowid)
    result = _parse(state["current_result_json"])
    if not isinstance(result, dict) or result.get("submission_id") != identity:
        raise ValueError("Saved trial result identity is inconsistent.")
    completion = reader.one("SELECT service_journal_id,admitted_at FROM evaluation_trial_completions WHERE submission_id=?", (identity,))
    if completion:
        params = _journal(reader, completion[0], run, _procedure(reader, run), "complete_trial", params=True)
        if not isinstance(params, dict) or params.get("submission_id") != identity:
            raise ValueError("Completion request belongs to another trial.")
    attempt = reader.one("SELECT service_journal_id,computation_id,feedback_succeeded FROM evaluation_trial_feedback_attempts WHERE rowid=(SELECT MAX(rowid) FROM evaluation_trial_feedback_attempts WHERE submission_id=?)", (identity,))
    feedback = "not_started"
    if attempt:
        _feedback_attempt(reader, scope, identity, attempt)
        feedback = "pending" if attempt[2] is None else "succeeded" if attempt[2] else "failed"
    for key in ("uncertainty", "cancel_requested"):
        if result is not None and type(result.get(key)) is not bool:
            raise ValueError("Saved trial flags are invalid.")
    return {**item, "generator_run_id": _stored_text(row["actor_run_id"]), "candidate_version": row["candidate_version"],
            "instance_version": row["instance_version"], "status": _stored_text(result["status"]) if result else None,
            "uncertainty": result["uncertainty"] if result else None, "cancel_requested": result["cancel_requested"] if result else None,
            "accepted_at": _time(state["accepted_at"]), "completed_at": _time(completion[1]) if completion else None,
            "abandoned_at": _time(state["abandoned_at"], True), "feedback_status": feedback}


def _feedback_attempt(reader, scope, identity, attempt):
    run = scope["evaluation_run_id"]
    if attempt["feedback_succeeded"] not in (None, 0, 1):
        raise ValueError("Invalid saved feedback outcome.")
    params = _journal(reader, attempt["service_journal_id"], run, _procedure(reader, run), "complete_trial", params=True)
    if not isinstance(params, dict) or set(params) != {"submission_id", "completion"} or params["submission_id"] != identity:
        raise ValueError("Feedback request belongs to another trial.")
    frozen = reader.one("SELECT completion_blob,feedback_input_blob FROM evaluation_trial_completions WHERE submission_id=?", (identity,))
    if frozen is None or not _same(reader.blob(frozen["completion_blob"])[1], params["completion"]):
        raise ValueError("Feedback request differs from the frozen completion.")
    computation = None
    if attempt["computation_id"] is not None:
        computation = reader.one("""SELECT evaluation_run_id,purpose,owner_version,cause_journal_id,
            cause_key,input_blob,function_pointer,finished_at FROM evaluation_computations WHERE computation_id=?""", (attempt["computation_id"],))
        pointer = "/spec/trials/" + scope["participant"].replace("~", "~0").replace("/", "~1") + "/feedback"
        if (computation is None or computation["evaluation_run_id"] != run or computation["purpose"] != "trial_feedback"
                or computation["owner_version"] != scope["evaluation_version"] or computation["function_pointer"] != pointer
                or computation["cause_journal_id"] != attempt["service_journal_id"]
                or computation["input_blob"] != frozen["feedback_input_blob"]
                or computation["cause_key"] != "trial-feedback:" + attempt["service_journal_id"]):
            raise ValueError("Trial feedback computation scope is inconsistent.")
    if attempt["feedback_succeeded"] is not None and (computation is None or computation["finished_at"] is None):
        raise ValueError("Feedback receipt precedes a finished computation.")
    return {"service_journal_id": _stored_text(attempt["service_journal_id"]),
            "computation_id": _stored_text(attempt["computation_id"]) if computation else None,
            "feedback_succeeded": None if attempt["feedback_succeeded"] is None else bool(attempt["feedback_succeeded"]),
            "finished_at": _time(computation["finished_at"], True) if computation else None}


def evaluation_search_overview(store, evaluation_version, evaluation_run_id):
    """List fixed Generator participants without reading runtime credentials."""
    scope = _arguments(evaluation_version, evaluation_run_id)
    try:
        with _reader(store) as reader:
            return {"status": "available", **scope, "participants": _scope(reader, evaluation_version, evaluation_run_id)}
    except _QueryTooLarge:
        return {"status": "query_too_large", **scope}


def evaluation_search_page(store, evaluation_version, evaluation_run_id, *, participant, kind, limit=10, cursor=None):
    """Page saved search facts. A cursor freezes membership, not mutable state."""
    from .evaluation_queries import _cursor, _decode, _limit, _scope as cursor_scope, _INVALID_CURSOR
    scope = _arguments(evaluation_version, evaluation_run_id, participant, kind)
    _limit(limit, 10, "limit")
    binding = cursor_scope(store, "search", [evaluation_version, evaluation_run_id, participant, kind])
    previous = _decode(cursor, binding)
    try:
        with _reader(store) as reader:
            generator = _scope(reader, evaluation_version, evaluation_run_id, participant)
            table, condition = _TABLES[kind], _condition(kind)
            parameters = (evaluation_run_id, participant)
            current = reader.db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table} WHERE {condition}", parameters).fetchone()[0]
            watermark = previous["watermark"] if previous else current
            if previous:
                for boundary in {watermark, previous["last"]}:
                    if reader.db.execute(f"SELECT 1 FROM {table} WHERE {condition} AND rowid=?", (*parameters, boundary)).fetchone() is None:
                        raise ValueError(_INVALID_CURSOR)
            end = min(watermark, previous["last"] - 1) if previous else watermark
            rows = reader.db.execute(f"SELECT rowid FROM {table} WHERE {condition} AND rowid<=? ORDER BY rowid DESC LIMIT ?",
                                     (*parameters, end, limit + 1)).fetchall()
            more, rows = len(rows) > limit, rows[:limit]
            return {"status": "available", **scope, "page": {"items": [_metadata(reader, scope, generator, row[0]) for row in rows],
                "limit": limit, "has_more": more, "next_cursor": _cursor(binding, watermark, rows[-1][0]) if more else None}}
    except (_QueryTooLarge, _DetailTooLarge):
        return {"status": "query_too_large", **scope}


def _references(reader, values, kind):
    if not isinstance(values, list) or len(values) > _ARRAY_ITEMS:
        raise _DetailTooLarge
    if any(not isinstance(value, str) for value in values) or len(set(values)) != len(values):
        raise ValueError("Duplicate saved search references.")
    for ref in values:
        reader.definition(ref, kind)


def _measurements(reader, values, scope, trial=None):
    if not isinstance(values, list) or len(values) > _ARRAY_ITEMS:
        raise _DetailTooLarge
    if any(not isinstance(identity, str) for identity in values) or len(set(values)) != len(values):
        raise ValueError("Invalid search measurement identities.")
    for identity in values:
        _stored_text(identity)
        row = reader.one("""SELECT evaluation_run_id,participant,purpose,trial_submission_id,
            task_instance_version,candidate_version FROM evaluation_measurements WHERE measurement_id=?""", (identity,))
        if row is None or row["evaluation_run_id"] != scope["evaluation_run_id"]:
            raise ValueError("Search measurement belongs to another run.")
        if trial and (row["participant"] != scope["participant"] or row["purpose"] != "trial" or row["trial_submission_id"] != scope["id"]
                or row["task_instance_version"] != trial["instance_version"] or row["candidate_version"] != trial["candidate_version"]):
            raise ValueError("Search measurement differs from its trial.")


def _detail(reader, scope, metadata, rowid):
    db, kind = reader.db, scope["kind"]
    run, participant, identity = scope["evaluation_run_id"], scope["participant"], scope["id"]
    if kind == "generator":
        row = reader.columns(_TABLES[kind], ("state_json", "finished_candidates_json"), rowid, detail=True)
        final = _parse(row["finished_candidates_json"]) if row["finished_candidates_json"] is not None else None
        if final is not None:
            _references(reader, final, "Candidate")
            finish = reader.one("SELECT service_journal_id FROM evaluation_generator_finishes WHERE actor_run_id=?", (identity,))
            if _journal(reader, finish[0], run, identity, "finish", params=True) != {"candidates": final}:
                raise ValueError("Generator finish list differs from its original request.")
        publications = reader.rows("SELECT candidate_version,service_journal_id,published_at FROM evaluation_generator_publications WHERE actor_run_id=? ORDER BY rowid", (identity,))
        saved = []
        for publication in publications:
            document = reader.definition(publication["candidate_version"], "Candidate")
            params = _journal(reader, publication["service_journal_id"], run, identity, "publish_candidate", params=True)
            if not _same(params, _parse(_raw({"candidate": document["spec"]}))):
                raise ValueError("Published Candidate differs from its original request.")
            saved.append({"candidate_version": publication["candidate_version"], "published_at": _time(publication["published_at"])})
        return {"state": row["state_json"] or "null", "finished_candidates": row["finished_candidates_json"] or "null",
                "published_candidates": _raw(saved)}
    if kind == "selection":
        row = reader.columns(_TABLES[kind], ("service_journal_id", "provenance_json"), rowid, detail=True)
        params = _journal(reader, row["service_journal_id"], run, _procedure(reader, run), "select_candidate", params=True)
        if (not isinstance(params, dict) or set(params) != {"participant", "candidate", "evidence"}
                or params["participant"] != participant or params["candidate"] != metadata["candidate_version"]):
            raise ValueError("Selection differs from its original request.")
        _measurements(reader, params["evidence"], scope)
        provenance = _parse(row["provenance_json"])
        if not isinstance(provenance, dict) or provenance.get("kind") not in ("finish", "publication", "trial"):
            raise ValueError("Generator selection provenance is invalid.")
        expected_keys = {"kind", "generator_run_id", "trial_submission_id" if provenance["kind"] == "trial" else "service_journal_id"}
        if set(provenance) != expected_keys:
            raise ValueError("Generator selection provenance fields are invalid.")
        _actor(reader, provenance.get("generator_run_id"), run, participant, _scope(reader, scope["evaluation_version"], run, participant))
        if provenance["kind"] == "trial":
            proof = reader.one("SELECT actor_run_id,candidate_version FROM evaluation_trial_submissions WHERE submission_id=? AND evaluation_run_id=? AND participant=?",
                               (provenance.get("trial_submission_id"), run, participant))
            if proof is None or proof[0] != provenance["generator_run_id"] or proof[1] != metadata["candidate_version"]:
                raise ValueError("Selection trial provenance is inconsistent.")
        else:
            table = "evaluation_generator_finishes" if provenance["kind"] == "finish" else "evaluation_generator_publications"
            proof = reader.one(f"SELECT service_journal_id FROM {table} WHERE actor_run_id=? AND service_journal_id=?",
                               (provenance["generator_run_id"], provenance.get("service_journal_id")))
            if proof is None:
                raise ValueError("Selection Generator provenance is inconsistent.")
            if provenance["kind"] == "publication" and db.execute("SELECT 1 FROM evaluation_generator_publications WHERE actor_run_id=? AND candidate_version=? AND service_journal_id=?",
                    (provenance["generator_run_id"], metadata["candidate_version"], proof[0])).fetchone() is None:
                raise ValueError("Selection publication Candidate differs.")
            if provenance["kind"] == "finish":
                candidates = _journal(reader, proof[0], run, provenance["generator_run_id"], "finish", params=True)
                actor_final = reader.one("SELECT finished_candidates_json FROM evaluation_actors WHERE run_id=?", (provenance["generator_run_id"],), detail=True)[0]
                if (not isinstance(candidates, dict) or set(candidates) != {"candidates"}
                        or actor_final is None or not _same(_parse(actor_final), candidates["candidates"])
                        or metadata["candidate_version"] not in candidates["candidates"]):
                    raise ValueError("Selection Candidate is absent from the Generator final list.")
            else:
                document = reader.definition(metadata["candidate_version"], "Candidate")
                original = _journal(reader, proof[0], run, provenance["generator_run_id"], "publish_candidate", params=True)
                if not _same(original, _parse(_raw({"candidate": document["spec"]}))):
                    raise ValueError("Selection publication differs from its original Candidate.")
        return {"provenance": row["provenance_json"], "evidence": _raw(params["evidence"])}
    row = reader.columns(_TABLES[kind], ("request_blob", "request_digest", "current_result_json", "service_journal_id"), rowid, detail=True)
    _, request = reader.blob(row["request_blob"])
    expected = {"submission_id": identity, "candidate": metadata["candidate_version"], "instance": metadata["instance_version"]}
    if request != expected or request_digest({"actor_run_id": metadata["generator_run_id"], "evaluation_run_id": run, "request": request}) != row["request_digest"]:
        raise ValueError("Trial request identity is inconsistent.")
    original = _journal(reader, row["service_journal_id"], run, metadata["generator_run_id"], "submit_trial", params=True)
    if original != {"request": expected}:
        raise ValueError("Trial submission differs from its original request.")
    result = _parse(row["current_result_json"])
    required = {"submission_id", "status", "uncertainty", "cancel_requested", "measurement_ids"}
    if not isinstance(result, dict) or not required <= set(result) <= required | {"feedback", "error"} or result["submission_id"] != identity:
        raise ValueError("Saved trial result is invalid.")
    _measurements(reader, result["measurement_ids"], scope, metadata)
    completion = reader.one("SELECT completion_blob FROM evaluation_trial_completions WHERE submission_id=?", (identity,))
    completion_raw = "null"
    if completion:
        completion_raw, value = reader.blob(completion[0])
        required = {"status", "measurement_ids", "scores"}
        if (not isinstance(value, dict) or not required <= set(value) <= required | {"error"}
                or not isinstance(value["scores"], list) or value["status"] not in ("succeeded", "failed", "cancelled", "unsupported")
                or ("error" in value and not isinstance(value["error"], str))):
            raise ValueError("Saved trial completion is invalid.")
        _measurements(reader, value["measurement_ids"], scope, metadata)
        if len(value["scores"]) > _ARRAY_ITEMS:
            raise _DetailTooLarge
        seen = set()
        for score in value["scores"]:
            if not isinstance(score, dict) or not isinstance(score.get("score_id"), str) or score["score_id"] in seen:
                raise ValueError("Invalid saved trial score identity.")
            seen.add(score["score_id"])
            saved = reader.one("SELECT rowid,evaluation_run_id,task_instance_version,candidate_version FROM evaluation_scores WHERE score_id=?", (score["score_id"],))
            if saved is None or (saved["evaluation_run_id"], saved["task_instance_version"], saved["candidate_version"]) != (run, metadata["instance_version"], metadata["candidate_version"]):
                raise ValueError("Trial score scope is inconsistent.")
            stored = reader.columns("evaluation_scores", ("result_json",), saved["rowid"], detail=True)[0]
            score_measurements = score.get("measurement_ids")
            if (not isinstance(score_measurements, list) or any(not isinstance(item, str) for item in score_measurements)
                    or not score_measurements or len(set(score_measurements)) != len(score_measurements)
                    or not _same(_parse(stored), score) or not set(score_measurements) <= set(value["measurement_ids"])):
                raise ValueError("Frozen completion score differs from its saved result.")
    attempts = reader.rows("SELECT service_journal_id,computation_id,feedback_succeeded FROM evaluation_trial_feedback_attempts WHERE submission_id=? ORDER BY rowid", (identity,))
    receipts = [_feedback_attempt(reader, scope, identity, attempt) for attempt in attempts]
    successful = [attempt for attempt in attempts if attempt["feedback_succeeded"] == 1]
    if ("feedback" in result) != bool(successful):
        raise ValueError("Trial feedback and successful computation receipt disagree.")
    if successful:
        if len(successful) != 1:
            raise ValueError("Trial has multiple successful feedback receipts.")
        output = reader.one("SELECT output_blob,error_json FROM evaluation_computations WHERE computation_id=?",
                            (successful[0]["computation_id"],), detail=True)
        if output is None or output["output_blob"] is None or output["error_json"] is not None or not _same(reader.blob(output["output_blob"])[1], result["feedback"]):
            raise ValueError("Trial feedback differs from its saved computation output.")
    return {"result": row["current_result_json"], "completion": completion_raw, "feedback_attempts": _raw(receipts)}


def evaluation_search_detail(store, evaluation_version, evaluation_run_id, *, participant, kind, identity, max_bytes=65536):
    """Inspect one search fact as bounded JSON text, retaining exact numbers."""
    from .evaluation_queries import _limit
    scope = _arguments(evaluation_version, evaluation_run_id, participant, kind)
    scope["id"] = _text(identity)
    _limit(max_bytes, _DETAIL_BYTES, "max_bytes")
    try:
        with _reader(store) as reader:
            generator = _scope(reader, evaluation_version, evaluation_run_id, participant)
            row = reader.db.execute(f"SELECT rowid FROM {_TABLES[kind]} WHERE {_IDS[kind]}=? AND {_condition(kind)}",
                                    (identity, evaluation_run_id, participant)).fetchone()
            if row is None:
                raise ValueError("Unknown search record for this participant and run.")
            metadata = _metadata(reader, scope, generator, row[0])
            response = {**scope, "metadata": metadata}
            try:
                parts = _detail(reader, scope, metadata, row[0])
                for raw in parts.values():
                    _parse(raw)
                detail_json = "{" + ",".join(_raw(key) + ":" + raw for key, raw in parts.items()) + "}"
                if len(detail_json.encode("utf-8")) > max_bytes:
                    raise _DetailTooLarge
                return {"status": "available", **response, "detail_json": detail_json}
            except _DetailTooLarge:
                return {"status": "too_large", **response}
    except (_QueryTooLarge, _DetailTooLarge):
        return {"status": "query_too_large", **scope}
