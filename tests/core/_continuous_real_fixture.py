"""A separate continuous fixture layered on immutable baseline definitions."""
from copy import deepcopy
from pathlib import Path
import shutil
import tempfile

from _interaction_real_fixture import build_interactive_job_shop, closed
from interactive_job_shop_fixture import FIXTURE
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


def build_continuous_job_shop(store, *, candidate_backend_binding):
    fixture = build_interactive_job_shop(store, candidate_backend_binding=candidate_backend_binding)
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory)
        shutil.copy2(FIXTURE / 'environment' / 'model.py', staged / 'model.py')
        for name in ('adapter.py', 'continuous_model.py'):
            shutil.copy2(FIXTURE / 'continuous-environment' / name, staged / name)
        environment_source = freeze_directory(store, staged)
    program = {'source': environment_source, 'command': ['python3', 'adapter.py'], 'options_schema': {'type': 'null'}}
    environment = register_definition(store, {'$schema': DEFINITION_SCHEMA, 'kind': 'Environment', 'spec': {
        'environment_interface': fixture['environment']['interface'], 'implementation': program,
        'mode': 'create', 'config': {}, 'backends': {}}}, artifact_id='continuous-job-shop-environment')['ref']
    sources = {name: freeze_directory(store, FIXTURE / ('continuous-' + name)) for name in ('candidate', 'functions')}
    proactive = {'source': sources['functions'], 'command': ['python3', 'observe_speed.py']}
    documents, refs = deepcopy(fixture['documents']), {}

    def save(name):
        refs[name] = register_definition(store, documents[name], artifact_id='continuous:' + name)['ref']
        return refs[name]

    task = documents['task']['spec']
    task['decisions']['dispatching']['observe']['delivery'] = 'continuous'
    task['decisions']['speed']['observe'] = {'delivery': 'continuous',
        'sources': {'temperature': {'kind': 'events', 'name': 'temperature', 'take': 'latest', 'window': 'system', 'missing': 'pass'}},
        'project': proactive, 'schema': closed({'temperature': {'type': ['number', 'null']}})}
    documents['instance']['spec']['task'] = save('task')
    documents['candidate']['spec']['implementations'][0]['task'] = refs['task']
    documents['candidate']['spec']['implementations'][0]['bindings']['controller']['program']['source'] = sources['candidate']
    save('instance')
    save('candidate')
    evaluation = documents['evaluation']['spec']
    evaluation.update(instances=[refs['instance']], participants={'controller': refs['candidate']},
        assignments=[{'participant': 'controller', 'instances': [refs['instance']]}], environments={'factory': environment})
    evaluation['procedure_options'].update(task=refs['task'], instance=refs['instance'])
    evaluation['permissions'] = {'source': freeze_directory(store, FIXTURE / 'service-functions'), 'command': ['python3', 'permissions.py']}
    save('evaluation')
    return {**fixture, 'refs': refs, 'documents': documents, 'functions': {**fixture['functions'], 'observe_speed': proactive, 'permissions': evaluation['permissions']},
            'environment': {**fixture['environment'], 'environment': environment, 'program': program}}
