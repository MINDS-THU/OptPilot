"""Synthetic saved search ledger: declarations and records only, no execution.

Use seed_search_fixture(store, source) in Core, bridge and Electron tests.
The fixture deliberately separates trial score (large integer) from feedback.
"""
from copy import deepcopy
from pathlib import Path

from optpilot._content_identity import request_digest
from optpilot._evaluation_requests import accept_request, reconcile_request
from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition, read_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation


def seed_search_fixture(store, source, *, trials=12):
    source = Path(source)
    source.mkdir(parents=True, exist_ok=True)
    (source / "never-run.py").write_text("raise RuntimeError('search inspection must never execute')\n")
    resource = freeze_directory(store, source)
    function = {"source": resource, "command": ["never-run"]}
    program = {**function, "options_schema": True}
    def document(kind, spec):
        return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}
    def save(kind, name, spec):
        return register_definition(store, document(kind, spec), artifact_id=name)["ref"]
    interface = save("EnvironmentInterface", "interface", {"operations": {"set": {
        "arguments_schema": True, "result_schema": True, "call_mode": "proactive"}}, "events": {}})
    environment = save("Environment", "environment", {"environment_interface": interface, "mode": "connect",
        "config": None, "backends": {}, "implementation": program})
    projection = {"sources": {}, "project": function, "schema": True}
    task = save("Task", "task", {"environment_interface": interface, "parameters": True,
        "context": projection, "decisions": {"choose": {"operations": ["set"], "arguments_scope": function,
        "value_schema": True, "call_mode": "proactive", "observe": projection}},
        "score": {"sources": {}, "compute": function, "schema": True, "interpretation": {"objectives": {}, "constraints": []}}})
    instance = save("TaskInstance", "instance", {"task": task, "parameters": None,
        "background": {"prepare": [], "programs": {}, "checks": []}})
    candidate = save("Candidate", "candidate", {"implementations": [{"task": task, "bindings": {"choice": {
        "kind": "value", "decision": "choose", "value": 2, "invoke": {"when": "on_start", "operation": "set"}}}}]})
    generator = save("CandidateGenerator", "generator", {"program": program, "options": {"private_option": "never expose"}})
    spec = {"instances": [instance], "participants": {"search": generator, "other": generator, "direct": candidate},
        "assignments": [], "procedure": program, "procedure_options": None, "environments": {"lab": environment}, "permissions": function,
        "trials": {name: {"instances": [instance], "feedback": function, "feedback_schema": True} for name in ("search", "other")},
        "budget": {"limits": []}, "report": {}}
    version = save("Evaluation", "evaluation", spec)
    other_version = save("Evaluation", "other-version", deepcopy(spec))
    runtime = document("RuntimeSettings", {"backends": {"local": {"adapter": program, "config": None, "credentials": {}}},
        "participants": {name: {"generator": "local"} for name in ("search", "other")}})
    runs = ("search-run", "other-run", "empty-run")
    for run in runs:
        allocate_evaluation(store, version, runtime, run_id=run, at=1)
        admit_evaluation(store, run, resolution={"private_provider": "never expose"}, procedure_run_id=run + "-procedure", at=2)
    def journal(run, actor, method, identity, params):
        request = accept_request(store, channel="service", scope_id=actor, request_id=identity,
                                 evaluation_run_id=run, actor_run_id=actor, method=method, params=params, at=3)
        return request["journal_id"]
    def terminal(identity, value):
        reconcile_request(store, identity, {"outcome": "ok", "value": value}, at=6)
    actors = {}
    for run in runs[:2]:
        for participant in ("search", "other"):
            actor = run + "-" + participant
            actors[(run, participant)] = actor
            with database(store) as db, transaction(db):
                db.execute("""INSERT INTO evaluation_actors(run_id,evaluation_run_id,role,managed,participant,
                    definition_version,definition_pointer,options_json,resolution_json,admitted_at,state_json)
                    VALUES (?,?,'generator',0,?,?,'/spec/program','{"private_option":"never expose"}',
                    '{"credentials":"never expose"}',3,'{"status":"running"}')""", (actor, run, participant, generator))
    submissions = []
    for run, participant in (("search-run", "search"), ("search-run", "other"), ("other-run", "search")):
        actor = actors[(run, participant)]
        for index in range(trials if (run, participant) == ("search-run", "search") else 1):
            identity = f"{run}-{participant}-trial-{index}"
            request = {"submission_id": identity, "candidate": candidate, "instance": instance}
            service = journal(run, actor, "submit_trial", identity, {"request": request})
            result = {"submission_id": identity, "status": "accepted", "uncertainty": False,
                      "cancel_requested": False, "measurement_ids": []}
            with database(store) as db, transaction(db):
                db.execute("""INSERT INTO evaluation_trial_submissions(submission_id,evaluation_run_id,actor_run_id,
                    participant,candidate_version,instance_version,service_journal_id,request_blob,request_digest,accepted_at,current_result_json)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (identity, run, actor, participant, candidate, instance, service,
                    put_json(db, request), request_digest({"actor_run_id": actor, "evaluation_run_id": run, "request": request}),
                    4, encode(result)))
            terminal(service, result)
            if (run, participant) == ("search-run", "search"):
                submissions.append(identity)
    run, participant = "search-run", "search"
    actor, procedure = actors[(run, participant)], run + "-procedure"
    trial = submissions[-1]
    with database(store) as db, transaction(db):
        private_blob = put_json(db, {"private_input": "never expose"})
        db.execute("INSERT INTO evaluation_systems(system_id,coordinator_id,clock_mode,boundary_json,first_seen_at) VALUES ('system','coordinator','external','{}',1)")
    opening = accept_request(store, channel="adapter", scope_id="", request_id="open", method="open", params={},
                             evaluation_run_id=run, environment_version=environment, at=2)["journal_id"]
    with database(store) as db, transaction(db):
        db.execute("""INSERT INTO evaluation_connections(connection_id,evaluation_run_id,environment_version,system_id,
            open_journal_id,initial_blob,events_json,adapter_description_json,resolution_json,session_json,opened_at)
            VALUES ('connection',?,?,'system',?,?,'[]','{}','{}','{}',2)""", (run, environment, opening, private_blob))
        db.execute("""INSERT INTO evaluation_candidate_runs(id,evaluation_run_id,participant,candidate_version,task_version,created_at)
            VALUES ('candidate-run',?,'search',?,?,3)""", (run, candidate, task))
        db.execute("""INSERT INTO evaluation_measurements(measurement_id,submission_id,submission_blob,submission_digest,
            evaluation_run_id,participant,purpose,trial_submission_id,task_instance_version,candidate_version,candidate_run_id,
            connection_id,status,start_json,end_json,created_at,updated_at)
            VALUES ('trial-measurement','measurement-submission',?,'digest',?,'search','trial',?,?,?,'candidate-run',
            'connection','completed','{"position":0}','{"position":1}',4,5)""", (private_blob, run, trial, instance, candidate))
    score = {"score_id": "trial-score", "measurement_ids": ["trial-measurement"], "status": "complete", "value": 9007199254740993}
    score_service = journal(run, procedure, "score", "score", {"measurement_ids": ["trial-measurement"]})
    completion = {"status": "succeeded", "measurement_ids": ["trial-measurement"], "scores": [score]}
    complete_service = journal(run, procedure, "complete_trial", "complete", {"submission_id": trial, "completion": completion})
    with database(store) as db, transaction(db):
        db.execute("""INSERT INTO evaluation_scores(score_id,evaluation_run_id,service_journal_id,accepted_order,
            task_instance_version,candidate_version,measurement_ids_json,frozen_input_blob,result_json,accepted_at,finished_at)
            VALUES ('trial-score',?,?,1,?,?,'["trial-measurement"]',?,?,4,5)""", (run, score_service, instance, candidate, private_blob, encode(score)))
        db.execute("INSERT INTO evaluation_trial_completions VALUES (?,?,?,?,5)", (trial, complete_service, put_json(db, completion), private_blob))
        db.execute("""INSERT INTO evaluation_computations(computation_id,evaluation_run_id,purpose,owner_version,function_pointer,
            cause_journal_id,cause_key,input_blob,resolution_json,output_blob,finished_at)
            VALUES ('feedback-computation',?,'trial_feedback',?,'/spec/trials/search/feedback',?,?,?,
            '{"credentials":"never expose"}',?,6)""", (run, version, complete_service, "trial-feedback:" + complete_service, private_blob, put_json(db, {"rank": 7})))
        db.execute("INSERT INTO evaluation_trial_feedback_attempts VALUES (?,?,'feedback-computation',1)", (complete_service, trial))
        result = {"submission_id": trial, "status": "succeeded", "uncertainty": False, "cancel_requested": False,
                  "measurement_ids": ["trial-measurement"], "feedback": {"rank": 7}}
        db.execute("UPDATE evaluation_trial_submissions SET current_result_json=? WHERE submission_id=?", (encode(result), trial))
    terminal(score_service, score)
    terminal(complete_service, result)
    publish_service = journal(run, actor, "publish_candidate", "publish", {"candidate": read_definition(store, candidate)["document"]["spec"]})
    finish_service = journal(run, actor, "finish", "finish", {"candidates": [candidate]})
    select_service = journal(run, procedure, "select_candidate", "select", {"participant": participant, "candidate": candidate,
                                                                                   "evidence": ["trial-measurement"]})
    with database(store) as db, transaction(db):
        db.execute("INSERT INTO evaluation_generator_publications VALUES (?,?,?,6)", (actor, candidate, publish_service))
        db.execute("INSERT INTO evaluation_generator_finishes VALUES (?,?,7)", (actor, finish_service))
        db.execute("UPDATE evaluation_actors SET finished_candidates_json=?,state_json=?,activity_ended_at=8 WHERE run_id=?",
                   (encode([candidate]), encode({"status": "succeeded"}), actor))
        db.execute("INSERT INTO evaluation_candidate_selections VALUES ('selection',?,?,?,?,?,8)",
                   (run, participant, candidate, select_service, encode({"kind": "finish", "generator_run_id": actor, "service_journal_id": finish_service})))
    terminal(publish_service, candidate)
    terminal(finish_service, None)
    terminal(select_service, "selection")
    return {"evaluation_version": version, "other_version": other_version, "run": run, "other_run": "other-run", "empty_run": "empty-run",
            "generator": generator, "candidate": candidate, "instance": instance, "actor": actor, "participant": participant,
            "submissions": submissions, "completed_trial": trial, "selection": "selection", "feedback_journal": complete_service}
