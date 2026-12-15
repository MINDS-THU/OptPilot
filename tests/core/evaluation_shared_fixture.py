"""Saved shared records for Core, bridge and UI checks; no program executes."""
from pathlib import Path

from optpilot._evaluation_store import put_json
from optpilot._experiment_store import database, encode, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA
from optpilot.evaluation_ledger import allocate_evaluation, admit_evaluation


def seed_shared_fixture(store, source, *, records=12):
    source = Path(source)
    source.mkdir(parents=True, exist_ok=True)
    (source / "never-run.py").write_text("raise RuntimeError('Shared record inspection must never execute')\n")
    resource = freeze_directory(store, source)
    function = {"source": resource, "command": ["never-run"]}
    program = {**function, "options_schema": True}
    def doc(kind, spec):
        return {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}
    def save(kind, name, spec):
        return register_definition(store, doc(kind, spec), artifact_id=name)["ref"]
    interface = save("EnvironmentInterface", "shared-interface", {"operations": {}, "events": {"tick": {"schema": True}}})
    environment = save("Environment", "shared-environment", {"environment_interface": interface, "mode": "create",
        "config": {"private_config": "DO_NOT_EXPOSE"}, "backends": {}, "implementation": program})
    foreign = save("Environment", "foreign-environment", {"environment_interface": interface, "mode": "connect",
        "config": None, "backends": {}, "implementation": program})
    spec = {"instances": [], "participants": {}, "assignments": [], "procedure": program, "procedure_options": None,
            "environments": {"lab": environment}, "permissions": function, "trials": {}, "budget": {"limits": []}, "report": {}}
    version = save("Evaluation", "shared-evaluation", spec)
    other_version = save("Evaluation", "other-shared-evaluation", {**spec, "environments": {"lab": foreign}})
    actors = {}
    for run, ref in (("shared-run", version), ("peer-run", version), ("foreign-run", other_version), ("empty-run", version)):
        allocate_evaluation(store, ref, doc("RuntimeSettings", {"backends": {}, "participants": {}}), run_id=run, at=1)
        actors[run] = admit_evaluation(store, run, resolution={"private_runtime": "DO_NOT_EXPOSE"}, at=2)["procedure_run_id"]
    boundary = '{"position":9007199254740993,"wall_time":10.00000000000000000001,"system_time":null}'
    with database(store) as db, transaction(db):
        secret = put_json(db, {"private_payload": "DO_NOT_EXPOSE"})
        db.execute("""INSERT INTO evaluation_systems(system_id,coordinator_id,clock_mode,last_position,boundary_json,first_seen_at)
            VALUES ('shared-system','private-coordinator','external',9007199254740993,?,1)""", (boundary,))
        def request(identity, run, env, method, connection=None, terminal=None, progress=None):
            db.execute("""INSERT INTO evaluation_requests(journal_id,channel,scope_id,request_id,evaluation_run_id,
                environment_version,connection_id,method,params_blob,content_digest,accepted_at,terminal_at,terminal_json,progress_json)
                VALUES (?,'adapter','',?,?,?,?,?,?,'digest',3,?,?,?)""",
                (identity, identity, run, env, connection, method, secret, 10 if terminal else None,
                 terminal, encode(progress or {})))
        for run, env, connection, sender in (("shared-run", environment, "owner-connection", "owner-sender"),
                                             ("peer-run", environment, "peer-connection", "peer-sender"),
                                             ("foreign-run", foreign, "foreign-connection", "foreign-sender")):
            request("open-" + run, run, env, "open")
            db.execute("""INSERT INTO evaluation_connections(connection_id,evaluation_run_id,environment_version,system_id,
                open_journal_id,initial_blob,events_json,adapter_description_json,resolution_json,session_json,opened_at)
                VALUES (?,?,?,'shared-system',?,?,'[]','{}','{"credentials":"DO_NOT_EXPOSE"}','{"session":"DO_NOT_EXPOSE"}',4)""",
                (connection, run, env, "open-" + run, secret))
            db.execute("""INSERT INTO evaluation_message_streams(sender_id,environment_version,system_id,registration_connection_id,registered_at)
                VALUES (?,?,'shared-system',?,5)""", (sender, env, connection))
        for index in range(records + 2):
            sender = "owner-sender" if index < records else "peer-sender" if index == records else "foreign-sender"
            identity = f"record-{index:03}"
            db.execute("""INSERT INTO evaluation_message_records(record_id,system_id,position,wall_time,message_id,sender_id,
                sequence,envelope_blob,payload_type) VALUES (?,'shared-system',?,6,?,?,?,?, 'event')""",
                (identity, 9007199254740000 + index, "message-" + identity, sender, index + 1, secret))
        # Synthetic saved measurement/control rows exercise author-query scope;
        # runtime admission and provider evidence have independent tests.
        for run, connection in (("shared-run", "owner-connection"), ("peer-run", "peer-connection")):
            db.execute("""INSERT INTO evaluation_candidate_runs(id,evaluation_run_id,participant,candidate_version,task_version,created_at)
                VALUES (?,?,'controller',?,?,3)""", ("candidate-" + run, run, version, version))
            db.execute("""INSERT INTO evaluation_measurements(measurement_id,submission_id,submission_blob,submission_digest,
                evaluation_run_id,participant,purpose,task_instance_version,candidate_version,candidate_run_id,connection_id,
                status,created_at,updated_at) VALUES (?,?,?,'digest',?,'controller','final',?,?,?,?,'completed',4,10)""",
                ("measurement-" + run, "measure-" + run, secret, run, version, version, "candidate-" + run, connection))
            db.execute("""INSERT INTO evaluation_control_assignments(assignment_id,measurement_id,source_key,actor_run_id,
                revision,active,control_blob,granted_scope_json,confirmed_boundary_json)
                VALUES (?,?,'candidate:choice',?,2,0,?,'{"private_control":"DO_NOT_EXPOSE"}',?)""",
                ("control-" + run, "measurement-" + run, actors[run], secret, boundary))
        request("advance-owner", "shared-run", environment, "advance", "owner-connection",
                '{"outcome":"ok","value":' + boundary + '}', {"system_advance": {"private_binding": "DO_NOT_EXPOSE"}})
        request("control-owner", "shared-run", environment, "set_access", "owner-connection",
                '{"outcome":"ok","value":{"assignment_id":"control-shared-run","revision":2,"active":false,"boundary":' + boundary + '}}',
                {"control_change": {"confirmed": True}})
        request("pending-close-owner", "shared-run", environment, "close", "owner-connection")
        request("advance-peer", "peer-run", environment, "advance", "peer-connection", '{"outcome":"ok","value":' + boundary + '}')
    return {"evaluation_version": version, "other_version": other_version, "environment": environment, "foreign_environment": foreign,
            "run": "shared-run", "peer_run": "peer-run", "empty_run": "empty-run", "connection": "owner-connection",
            "peer_connection": "peer-connection", "foreign_connection": "foreign-connection", "boundary_json": boundary,
            "visible_record_count": records + 1, "foreign_record": f"record-{records + 1:03}"}
