"""Atomic first-version authoring without running referenced programs."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from optpilot._experiment_store import database, persist_version, transaction
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import (
    DefinitionCreationConflict, create_definition, definition_page, read_definition, register_definition,
)
from optpilot.definition_validation import DEFINITION_SCHEMA

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures/definition-v1/material'


def interface():
    return {'$schema': DEFINITION_SCHEMA, 'kind': 'EnvironmentInterface', 'spec': {'operations': {}, 'events': {}}}


class DefinitionCreationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'

    def create(self, document=None, **kwargs):
        return create_definition(self.store, document or interface(), artifact_id='new-interface', **kwargs)

    def test_first_version_is_idempotent_even_after_later_derived_versions(self):
        first = self.create(name='First')
        self.assertEqual(first['revision'], 1)
        self.assertNotIn('derivation', read_definition(self.store, first['ref']))
        self.assertEqual(self.create(name='First'), first)
        changed = interface()
        changed['spec']['events']['ready'] = {'schema': True}
        revised = register_definition(self.store, changed, artifact_id='new-interface', name='Later', base_version=first['ref'], summary='Add event')
        self.assertEqual(revised['revision'], 2)
        self.assertEqual(self.create(name='First'), first)
        with self.assertRaises(DefinitionCreationConflict):
            self.create(changed, name='Later')
        self.assertEqual(len(definition_page(self.store)['definitions']), 2)

    def test_existing_identity_rejects_different_document_name_kind_or_format(self):
        first = self.create(name='First')
        changed = interface()
        changed['spec']['events']['ready'] = {'schema': True}
        for document, name in [(changed, 'First'), (interface(), 'Renamed'), ({'$schema': DEFINITION_SCHEMA, 'kind': 'TaskSuite', 'spec': {'name': 'Suite', 'instances': []}}, 'First')]:
            with self.subTest(document=document, name=name), self.assertRaises(DefinitionCreationConflict):
                self.create(document, name=name)
        self.assertEqual(read_definition(self.store, first['ref'])['document'], interface())
        self.assertEqual(len(definition_page(self.store)['definitions']), 1)
        with database(self.store) as db, transaction(db):
            persist_version(db, {'id': 'legacy', 'name': 'Legacy', 'kind': 'environment', 'dependencies': []})
        with self.assertRaises(DefinitionCreationConflict):
            create_definition(self.store, interface(), artifact_id='legacy')

    def test_invalid_and_wrong_kind_links_leave_no_saved_version(self):
        runtime = {'$schema': DEFINITION_SCHEMA, 'kind': 'RuntimeSettings', 'spec': {'backends': {}, 'participants': {}}}
        with self.assertRaisesRegex(ValueError, 'launch configuration'):
            self.create(runtime)
        self.assertFalse(self.store.exists())
        first = self.create()
        invalid = {'$schema': DEFINITION_SCHEMA, 'kind': 'TaskSuite', 'spec': {'name': 'Suite', 'instances': [first['ref']]}}
        with self.assertRaisesRegex(ValueError, 'TaskInstance'):
            create_definition(self.store, invalid, artifact_id='invalid-suite')
        self.assertEqual(len(definition_page(self.store)['definitions']), 1)

    def test_concurrent_distinct_content_has_one_first_version(self):
        # Initialize schema once so this tests the create transaction, not
        # simultaneous schema installation on a previously absent database.
        with database(self.store):
            pass
        barrier = threading.Barrier(2)
        def save(name):
            barrier.wait(timeout=10)
            try:
                return self.create(name=name)
            except DefinitionCreationConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, ['First author', 'Second author']))
        self.assertEqual(sum(item is not None for item in results), 1)
        self.assertEqual(len(definition_page(self.store)['definitions']), 1)
        self.assertEqual(next(item for item in results if item)['revision'], 1)

    def test_concurrent_identical_requests_return_one_identity(self):
        with database(self.store):
            pass
        barrier = threading.Barrier(2)
        def save(_):
            barrier.wait(timeout=10)
            return self.create(name='Same')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(definition_page(self.store)['definitions']), 1)

    def test_idempotent_retry_still_verifies_frozen_bytes(self):
        source = self.root / 'source'
        source.mkdir()
        (source / 'entry.py').write_text('raise RuntimeError("Never execute")')
        frozen = freeze_directory(self.store, source)
        document = {'$schema': DEFINITION_SCHEMA, 'kind': 'CandidateGenerator', 'spec': {'program': {'source': frozen, 'command': ['python', 'entry.py'], 'options_schema': {'type': 'null'}}, 'options': None}}
        create_definition(self.store, document, artifact_id='generator')
        with database(self.store) as db, transaction(db):
            db.execute('UPDATE blobs SET bytes=? WHERE id=?', (b'tampered', frozen['ref']))
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            create_definition(self.store, document, artifact_id='generator')

    def test_all_eight_kinds_create_without_execution(self):
        code = self.root / 'code'
        code.mkdir()
        (code / 'entry.py').write_text('raise RuntimeError("Never execute")')
        source = freeze_directory(self.store, code)
        versions, kinds = {}, set()
        def resolve(value):
            if isinstance(value, dict):
                if set(value) == {'class', 'ref'} and value['class'] == 'Directory':
                    return copy.deepcopy(source)
                return {key: resolve(child) for key, child in value.items()}
            if isinstance(value, list):
                return [resolve(child) for child in value]
            return versions.get(value, value) if isinstance(value, str) else value
        with patch('subprocess.Popen', side_effect=AssertionError('Authoring cannot execute programs')):
            for alias, filename in json.loads((FIXTURES / 'index.json').read_text())['definitions'].items():
                document = resolve(json.loads((FIXTURES / filename).read_text()))
                saved = create_definition(self.store, document, artifact_id=alias)
                self.assertEqual(saved['revision'], 1)
                self.assertEqual(create_definition(self.store, document, artifact_id=alias), saved)
                versions[alias] = saved['ref']
                kinds.add(saved['kind'])
        self.assertEqual(len(kinds), 8)
        with database(self.store) as db:
            for table in ('evaluation_runs', 'evaluation_executions', 'evaluation_measurements'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
