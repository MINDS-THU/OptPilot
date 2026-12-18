"""Durable Generator publication, finish, and organizer selection."""

from __future__ import annotations

import json
from uuid import uuid4

from ._content_identity import request_digest
from ._definition_semantics import iter_resource_references, iter_version_references
from ._evaluation_requests import _read_request, _reconcile_request
from ._evaluation_store import finite_time, fixed_definition, get_actor, get_run, text
from ._experiment_store import DEFINITION_RECORD_FORMAT, database, encode, persist_version, transaction
from .definition_store import _validate_links
from .definition_validation import DEFINITION_SCHEMA, require_definition_document


def _scope(db, journal_id, method):
    journal = _read_request(db, journal_id)
    actor = get_actor(db, journal["actor_run_id"])
    run = get_run(db, actor["evaluation_run_id"])
    role = "procedure" if method == "select_candidate" else "generator"
    if (journal["channel"] != "service" or journal["method"] != method or actor["role"] != role
            or actor["managed"] or journal["evaluation_run_id"] != run["id"] or journal["scope_id"] != actor["run_id"]
            or any(journal[key] is not None for key in ("environment_version", "connection_id", "parent_journal_id", "step_key"))):
        raise ValueError("Service journal is outside the authenticated program's scope.")
    if role == "generator":
        from ._generator_services import _generator_service_authorized

        _generator_service_authorized(db, journal)
    else:
        receipt = journal["progress"].get("procedure_service", {})
        if actor["run_id"] != run["procedure_run_id"] or receipt.get("handler_dispatched") is not True:
            raise ValueError("Selection requires the authorized procedure dispatch.")
    return journal, actor, run


def _active(journal, actor, run, at):
    if (run["admitted_at"] is None or run["activity_ended_at"] is not None or run["sealed_at"] is not None
            or actor["activity_ended_at"] is not None):
        raise ValueError("Program and Evaluation must be active.")
    if at < max(run["admitted_at"], actor["admitted_at"], journal["accepted_at"]):
        raise ValueError("Service effect cannot precede admission or request acceptance.")


def _require_mutable_generator(db, journal):
    from ._generator_services import _generator_service_authorized

    _generator_service_authorized(db, journal, mutable=True)


def _reply(db, journal, value, at):
    _, conflict = _reconcile_request(db, journal["journal_id"], {"outcome": "ok", "value": value}, at=at)
    if conflict is not None:
        raise conflict


def _terminal(journal):
    result = journal["terminal"]
    if result is not None and result["outcome"] != "ok":
        raise ValueError("The original service request has a saved rejection.")
    return result


def _publication(db, actor_run_id, candidate):
    row = db.execute("SELECT * FROM evaluation_generator_publications WHERE actor_run_id=? AND candidate_version=?",
                     (actor_run_id, candidate)).fetchone()
    if row is None:
        return None
    journal = _read_request(db, row["service_journal_id"])
    if (journal["method"] != "publish_candidate" or journal["actor_run_id"] != actor_run_id
            or journal["terminal"] != {"outcome": "ok", "value": candidate}
            or journal["params"] != {"candidate": fixed_definition(db, candidate, "Candidate")["spec"]}):
        raise ValueError("Saved publication differs from its original request and version.")
    return {"kind": "publication", "generator_run_id": actor_run_id, "service_journal_id": row["service_journal_id"]}


def _finish_list(db, actor):
    row = db.execute("SELECT * FROM evaluation_generator_finishes WHERE actor_run_id=?", (actor["run_id"],)).fetchone()
    raw = actor["finished_candidates_json"]
    if row is None and raw is None:
        return None, None
    if row is None or raw is None:
        raise ValueError("Generator finish receipt and final list disagree.")
    value = json.loads(raw)
    journal = _read_request(db, row["service_journal_id"])
    if (journal["method"] != "finish" or journal["actor_run_id"] != actor["run_id"]
            or journal["params"] != {"candidates": value} or journal["terminal"] != {"outcome": "ok", "value": None}):
        raise ValueError("Saved final list differs from its original finish request.")
    return value, row["service_journal_id"]


def _trial_candidate_origin(db, evaluation_run_id, participant, candidate, *, actor_run_id=None):
    from ._evaluation_trials import _saved_identity

    row = db.execute("""SELECT * FROM evaluation_trial_submissions WHERE evaluation_run_id=? AND participant=?
        AND candidate_version=? AND (? IS NULL OR actor_run_id=?) ORDER BY rowid LIMIT 1""",
        (evaluation_run_id, participant, candidate, actor_run_id, actor_run_id)).fetchone()
    if row is None:
        return None
    identity = _saved_identity(db, row)
    actor = get_actor(db, identity["actor_run_id"])
    journal = _read_request(db, row["service_journal_id"])
    if (actor["role"] != "generator" or actor["participant"] != participant or actor["evaluation_run_id"] != evaluation_run_id
            or journal["method"] != "submit_trial" or journal["actor_run_id"] != actor["run_id"]
            or journal["params"] != {"request": identity["request"]} or journal["terminal"] is None
            or journal["terminal"]["outcome"] != "ok"):
        raise ValueError("Accepted trial lacks its original Generator provenance.")
    return {"kind": "trial", "generator_run_id": actor["run_id"], "trial_submission_id": row["submission_id"]}


def _candidate_origin(db, run, participant, candidate):
    """Return the Evaluation-local proof that this participant can use a version."""
    evaluation = fixed_definition(db, run["evaluation_version"], "Evaluation")["spec"]
    fixed = evaluation["participants"].get(participant)
    if fixed is None:
        return None
    if fixed_definition(db, fixed, ("Candidate", "CandidateGenerator"))["kind"] == "Candidate":
        return {"kind": "direct", "candidate": fixed} if candidate == fixed else None
    for actor in db.execute("""SELECT * FROM evaluation_actors WHERE evaluation_run_id=? AND role='generator'
        AND participant=? AND definition_version=? ORDER BY rowid""", (run["id"], participant, fixed)):
        final, journal_id = _finish_list(db, actor)
        if final is not None and candidate in final:
            return {"kind": "finish", "generator_run_id": actor["run_id"], "service_journal_id": journal_id}
        origin = _publication(db, actor["run_id"], candidate)
        if origin is not None:
            return origin
    return _trial_candidate_origin(db, run["id"], participant, candidate)


def _contains_option(value, ref):
    if isinstance(value, dict):
        return any(_contains_option(item, ref) for item in value.values())
    if isinstance(value, list):
        return any(_contains_option(item, ref) for item in value)
    return value == ref


def _generator_has_candidate(db, actor, candidate):
    options = json.loads(actor["options_json"])
    return _publication(db, actor["run_id"], candidate) is not None or _contains_option(options, candidate)


def _publication_resources(db, actor, generator):
    resources = {(item["class"], item["ref"]) for _, item in iter_resource_references(generator)}
    for row in db.execute("""SELECT journal_id FROM evaluation_requests WHERE channel='service' AND actor_run_id=?
        AND method IN ('read_artifact','save_artifact') AND terminal_json IS NOT NULL""", (actor["run_id"],)):
        journal = _read_request(db, row["journal_id"])
        if (journal["terminal"]["outcome"] == "ok" and "generator_trial_service" in journal["progress"]):
            item = journal["params"]["ref"] if journal["method"] == "read_artifact" else journal["terminal"]["value"]
            resources.add((item["class"], item["ref"]))
    return resources


def publish_candidate(store, service_journal_id, *, at=None):
    """Validate and save a Generator's Candidate and its publication together."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        journal, actor, run = _scope(db, service_journal_id, "publish_candidate")
        terminal = _terminal(journal)
        if terminal is not None:
            if _publication(db, actor["run_id"], terminal["value"]) is None:
                raise ValueError("Saved publication reply lacks publication provenance.")
            return terminal["value"]
        _active(journal, actor, run, timestamp)
        _require_mutable_generator(db, journal)
        if _finish_list(db, actor)[0] is not None:
            raise ValueError("A finished Generator cannot publish another Candidate.")
        if set(journal["params"]) != {"candidate"}:
            raise ValueError("publish_candidate expects exactly one Candidate.")
        document = {"$schema": DEFINITION_SCHEMA, "kind": "Candidate", "spec": journal["params"]["candidate"]}
        require_definition_document(document)
        generator = fixed_definition(db, actor["definition_version"], "CandidateGenerator")
        available = _publication_resources(db, actor, generator)
        if any((item["class"], item["ref"]) not in available for _, item in iter_resource_references(document)):
            raise ValueError("Candidate uses a resource outside this Generator's publication grants.")
        _validate_links(db, document)
        artifact = "generated-candidate-" + request_digest(actor["run_id"])
        record = {"format": DEFINITION_RECORD_FORMAT, "id": artifact, "name": artifact, "kind": "Candidate", "document": document,
                  "dependencies": sorted({ref for _, ref, _ in iter_version_references(document)})}
        candidate = persist_version(db, record)
        if _publication(db, actor["run_id"], candidate) is None:
            db.execute("INSERT INTO evaluation_generator_publications VALUES (?,?,?,?)",
                       (actor["run_id"], candidate, service_journal_id, timestamp))
        _reply(db, journal, candidate, timestamp)
        return candidate


def finish_generator(store, service_journal_id, *, at=None):
    """Freeze the first authorized final list, including a deliberate empty list."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        journal, actor, run = _scope(db, service_journal_id, "finish")
        original, _ = _finish_list(db, actor)
        if set(journal["params"]) != {"candidates"}:
            raise ValueError("finish expects exactly the final Candidate list.")
        values = journal["params"]["candidates"]
        if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values) or len(set(values)) != len(values):
            raise ValueError("finish requires a list of distinct fixed Candidate references.")
        terminal = _terminal(journal)
        if original is not None:
            if original != values:
                raise ValueError("The Generator's final Candidate list is already frozen.")
            if terminal is None:
                _reply(db, journal, None, timestamp)
            return
        if terminal is not None:
            raise ValueError("Saved finish reply lacks the original final list.")
        _active(journal, actor, run, timestamp)
        _require_mutable_generator(db, journal)
        for candidate in values:
            if (not _generator_has_candidate(db, actor, candidate)
                    and _trial_candidate_origin(db, run["id"], actor["participant"], candidate, actor_run_id=actor["run_id"]) is None):
                raise ValueError("Final Candidate is unavailable to this Generator.")
            document = fixed_definition(db, candidate, "Candidate")
            _validate_links(db, document)
        state = None if actor["state_json"] is None else {**json.loads(actor["state_json"]), "candidates": values}
        db.execute("INSERT INTO evaluation_generator_finishes VALUES (?,?,?)", (actor["run_id"], service_journal_id, timestamp))
        db.execute("UPDATE evaluation_actors SET finished_candidates_json=?,state_json=? WHERE run_id=?",
                   (encode(values), None if state is None else encode(state), actor["run_id"]))
        _reply(db, journal, None, timestamp)


def _selected_row(db, row):
    journal = _read_request(db, row["service_journal_id"])
    params = journal["params"]
    if (journal["method"] != "select_candidate" or journal["evaluation_run_id"] != row["evaluation_run_id"]
            or params.get("participant") != row["participant"] or params.get("candidate") != row["candidate_version"]
            or journal["terminal"] != {"outcome": "ok", "value": row["selection_id"]}):
        raise ValueError("Saved selection differs from its original procedure request.")
    result = dict(row)
    result["evidence"] = params["evidence"]
    result["provenance"] = json.loads(result.pop("provenance_json"))
    return result


def _selection(db, evaluation_run_id, participant, candidate):
    row = db.execute("""SELECT * FROM evaluation_candidate_selections WHERE evaluation_run_id=?
        AND participant=? AND candidate_version=?""", (evaluation_run_id, participant, candidate)).fetchone()
    return None if row is None else _selected_row(db, row)


def _has_candidate_selection(db, evaluation_run_id, participant, candidate):
    return _selection(db, evaluation_run_id, participant, candidate) is not None


def _selected_candidates(db, evaluation_run_id, participant):
    rows = db.execute("""SELECT * FROM evaluation_candidate_selections WHERE evaluation_run_id=?
        AND participant=? ORDER BY rowid""", (evaluation_run_id, participant))
    return [_selected_row(db, row)["candidate_version"] for row in rows]


def select_candidate(store, service_journal_id, *, at=None):
    """Record a fixed Candidate and the organizer's original measurement evidence."""
    timestamp = finite_time(at)
    with database(store) as db, transaction(db):
        journal, actor, run = _scope(db, service_journal_id, "select_candidate")
        params = journal["params"]
        if set(params) != {"participant", "candidate", "evidence"} or not isinstance(params["participant"], str):
            raise ValueError("select_candidate expects participant, Candidate version and measurement evidence.")
        participant, candidate = params["participant"], text(params["candidate"], "candidate")
        existing = _selection(db, run["id"], participant, candidate)
        terminal = _terminal(journal)
        if terminal is not None:
            if existing is None or terminal["value"] != existing["selection_id"]:
                raise ValueError("Saved service reply lacks its Candidate selection.")
            return existing
        _active(journal, actor, run, timestamp)
        evidence = params["evidence"]
        if (not isinstance(evidence, list) or any(not isinstance(item, str) or not item for item in evidence)
                or len(set(evidence)) != len(evidence)):
            raise ValueError("Selection evidence must contain distinct measurement identities.")
        if any(db.execute("SELECT 1 FROM evaluation_measurements WHERE evaluation_run_id=? AND measurement_id=?",
                          (run["id"], item)).fetchone() is None for item in evidence):
            raise ValueError("Selection evidence contains an unavailable measurement.")
        if existing is not None:
            _reply(db, journal, existing["selection_id"], timestamp)
            return existing
        origin = _candidate_origin(db, run, participant, candidate)
        if origin is None:
            raise ValueError("Candidate has no admissible origin for this participant.")
        _validate_links(db, fixed_definition(db, candidate, "Candidate"))
        identity = "selection-" + uuid4().hex
        db.execute("INSERT INTO evaluation_candidate_selections VALUES (?,?,?,?,?,?,?)",
                   (identity, run["id"], participant, candidate, service_journal_id, encode(origin), timestamp))
        _reply(db, journal, identity, timestamp)
        from ._evaluation_results import _refresh_report_if_supported

        _refresh_report_if_supported(db, run["id"], at=timestamp)
        return _selection(db, run["id"], participant, candidate)
