"""One actual job and two Candidate bindings exercise scheduled feedback."""

from copy import deepcopy

from _interaction_real_fixture import build_interactive_job_shop, closed
from interactive_job_shop_fixture import FIXTURE
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def build_reward_stop_job_shop(store, *, candidate_backend_binding, fail_final=False):
    baseline = build_interactive_job_shop(store, candidate_backend_binding=candidate_backend_binding)
    sources = {
        name: freeze_directory(store, FIXTURE / "reward-stop" / name)
        for name in ("candidate", "functions", "procedure")
    }

    def save(name, kind, spec):
        document = {"$schema": DEFINITION_SCHEMA, "kind": kind, "spec": spec}
        return register_definition(store, document, artifact_id="reward-stop:" + name)["ref"]

    task = deepcopy(baseline["documents"]["task"]["spec"])
    task["reward"] = {
        "sources": {"temperatures": {"kind": "events", "name": "temperature", "take": "history", "window": "measurement"}},
        "compute": {"source": sources["functions"], "command": ["python3", "feedback.py", "reward", str(int(fail_final))]},
        "schedule": {"at_start": True, "on": [{"kind": "event", "name": "temperature"}], "at_end": True},
        "recipients": ["dispatching"],
        "schema": closed({"temperatures": {"type": "array", "items": {"type": "number"}}}),
    }
    task["stop"] = {
        "sources": {"completed": {"kind": "events", "name": "job_completed", "take": "history", "window": "measurement"}},
        "compute": {"source": sources["functions"], "command": ["python3", "feedback.py", "stop"]},
        "schedule": {"on": [{"kind": "event", "name": "job_completed"}]},
    }
    task_ref = save("task", "Task", task)
    instance = deepcopy(baseline["documents"]["instance"]["spec"])
    instance["task"] = task_ref
    instance_ref = save("instance", "TaskInstance", instance)
    candidate_program = {"source": sources["candidate"], "command": ["python3", "controller.py"],
                         "options_schema": closed({"receives_reward": {"type": "boolean"}, "fail_final": {"type": "boolean"}})}
    candidate_ref = save("candidate", "Candidate", {"implementations": [{"task": task_ref, "bindings": {
        name: {"kind": "program", "decisions": [decision], "program": candidate_program,
               "options": {"receives_reward": name == "controller", "fail_final": fail_final}}
        for name, decision in (("controller", "dispatching"), ("observer", "speed"))
    }}]})
    evaluation = deepcopy(baseline["documents"]["evaluation"]["spec"])
    evaluation["instances"] = [instance_ref]
    evaluation["participants"] = {"controller": candidate_ref}
    evaluation["assignments"] = [{"participant": "controller", "instances": [instance_ref]}]
    evaluation["procedure"].update(source=sources["procedure"])
    evaluation["procedure"]["options_schema"]["properties"]["fail_final"] = {"type": "boolean"}
    evaluation["procedure"]["options_schema"]["required"].append("fail_final")
    options = evaluation["procedure_options"]
    options.update(task=task_ref, instance=instance_ref, fail_final=fail_final)
    options["initial"]["jobs"] = options["initial"]["jobs"][:1]
    evaluation_ref = save("evaluation", "Evaluation", evaluation)
    return {"evaluation": evaluation_ref, "runtime": baseline["runtime"], "initialization_schema": baseline["initialization_schema"]}
