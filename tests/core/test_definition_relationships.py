"""Incoming fixed relationships, frozen membership and read-only inspection."""
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from optpilot._experiment_store import database, read_database, transaction
from optpilot.definition_relationships import definition_relation_page
from optpilot.definition_resources import freeze_directory
from optpilot.definition_store import register_definition
from optpilot.definition_validation import DEFINITION_SCHEMA


class DefinitionRelationshipsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / 'store'
        self.interface = {'$schema': DEFINITION_SCHEMA, 'kind': 'EnvironmentInterface',
                          'spec': {'operations': {}, 'events': {}}}
        self.ref = register_definition(self.store, self.interface, artifact_id='interface')['ref']
        source = self.root / 'source'
        source.mkdir()
        (source / 'never.py').write_text("raise RuntimeError('must not execute')\n")
        self.program = {'source': freeze_directory(self.store, source), 'command': ['never'], 'options_schema': True}

    def dependent(self, name, *, interface=None):
        document = {'$schema': DEFINITION_SCHEMA, 'kind': 'Environment', 'spec': {
            'environment_interface': interface or self.ref, 'implementation': self.program,
            'mode': 'create', 'config': {'secret': 'not returned'}, 'backends': {}}}
        return register_definition(self.store, document, artifact_id=name)

    def derived(self, name):
        return register_definition(self.store, self.interface, artifact_id='interface', name=name,
                                   base_version=self.ref, summary='new named version')

    def test_dependent_and_derived_have_distinct_membership_and_no_payload(self):
        env = self.dependent('env')
        child = self.derived('new')
        dependent = definition_relation_page(self.store, self.ref, relation='dependent')
        derived = definition_relation_page(self.store, self.ref, relation='derived')
        self.assertEqual([row['ref'] for row in dependent['definitions']], [env['ref']])
        self.assertEqual([row['ref'] for row in derived['definitions']], [child['ref']])
        self.assertEqual(derived['definitions'][0]['base_ref'], self.ref)
        self.assertEqual(set(dependent['definitions'][0]), {'ref', 'artifact_id', 'name', 'kind', 'revision', 'base_ref'})
        self.assertNotIn('secret', repr(dependent))
        self.assertEqual(dependent['root_ref'], self.ref)
        self.assertFalse(dependent['has_more'])
        self.assertIsNone(dependent['next_cursor'])

    def test_cursor_freezes_membership_and_is_scoped_to_relation_root_and_store(self):
        for relation, create in [('dependent', self.dependent), ('derived', self.derived)]:
            with self.subTest(relation=relation):
                first = create(relation + '-first')
                second = create(relation + '-second')
                page = definition_relation_page(self.store, self.ref, relation=relation, limit=1)
                self.assertEqual(page['definitions'][0]['ref'], second['ref'])
                create(relation + '-late')
                rest = definition_relation_page(self.store, self.ref, relation=relation, limit=1, cursor=page['next_cursor'])
                self.assertEqual(rest['definitions'][0]['ref'], first['ref'])
                self.assertFalse(rest['has_more'])
                for root, selected in [(second['ref'], relation), (self.ref, 'derived' if relation == 'dependent' else 'dependent')]:
                    with self.assertRaisesRegex(ValueError, 'Invalid cursor'):
                        definition_relation_page(self.store, root, relation=selected, cursor=page['next_cursor'])
                with self.assertRaisesRegex(ValueError, 'Invalid cursor'):
                    definition_relation_page(self.root / 'other', self.ref, relation=relation, cursor=page['next_cursor'])

    def test_inspection_preserves_database_and_execution_count(self):
        self.dependent('env')
        self.derived('new')
        db_path = self.store / 'experiments.sqlite3'
        before = hashlib.sha256(db_path.read_bytes()).hexdigest()
        for relation in ('dependent', 'derived'):
            definition_relation_page(self.store, self.ref, relation=relation)
        self.assertEqual(hashlib.sha256(db_path.read_bytes()).hexdigest(), before)
        with database(self.store) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evaluation_executions').fetchone()[0], 0)

    def test_invalid_limits_refs_relations_and_cursors(self):
        for limit in (0, 51, True, 1.2):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                definition_relation_page(self.store, self.ref, relation='dependent', limit=limit)
        for ref in ('latest', None, ['bad']):
            with self.assertRaises(ValueError):
                definition_relation_page(self.store, ref, relation='dependent')
        for relation in ('all', None):
            with self.assertRaises(ValueError):
                definition_relation_page(self.store, self.ref, relation=relation)
        for cursor in ('', 'x' * 2049, False):
            with self.assertRaisesRegex(ValueError, 'Invalid cursor'):
                definition_relation_page(self.store, self.ref, relation='dependent', cursor=cursor)

    def test_forged_reverse_index_and_derivation_are_rejected(self):
        unrelated = register_definition(self.store, self.interface, artifact_id='other')['ref']
        env = self.dependent('env', interface=unrelated)
        with database(self.store) as db, transaction(db):
            db.execute('INSERT INTO version_edges(source,target) VALUES (?,?)', (env['ref'], self.ref))
        with self.assertRaisesRegex(ValueError, 'index differs'):
            definition_relation_page(self.store, self.ref, relation='dependent')
        with database(self.store) as db, transaction(db):
            db.execute('INSERT INTO version_derivations(version,base,summary,created) VALUES (?,?,?,?)',
                       (unrelated, self.ref, '', 'now'))
        with self.assertRaisesRegex(ValueError, 'original artifact'):
            definition_relation_page(self.store, self.ref, relation='derived')

    def test_tampered_definition_and_byte_work_limits_are_rejected(self):
        self.dependent('env')
        with patch('optpilot.definition_relationships._MAX_DEFINITION_BYTES', 10):
            with self.assertRaisesRegex(ValueError, 'byte budget'):
                definition_relation_page(self.store, self.ref, relation='dependent')
        with patch('optpilot.definition_relationships._SQL_STEPS', 0):
            for i in range(150):
                self.dependent('wide-' + str(i))
            with self.assertRaisesRegex(ValueError, 'work budget'):
                definition_relation_page(self.store, self.ref, relation='dependent', limit=50)
        env = self.dependent('tampered-latest')
        with database(self.store) as db, transaction(db):
            db.execute("UPDATE versions SET spec=replace(spec, 'not returned', 'changed') WHERE id=?", (env['ref'],))
        with self.assertRaisesRegex(ValueError, 'integrity'):
            definition_relation_page(self.store, self.ref, relation='dependent', limit=50)

    def test_oversized_utf8_metadata_is_not_truncated_into_identity(self):
        self.dependent('界' * 1400)
        with self.assertRaisesRegex(ValueError, 'metadata exceeds'):
            definition_relation_page(self.store, self.ref, relation='dependent')

    def test_empty_relationships_and_unknown_root(self):
        self.assertEqual(definition_relation_page(self.store, self.ref, relation='dependent')['definitions'], [])
        with self.assertRaisesRegex(ValueError, 'Unknown definition'):
            definition_relation_page(self.store, 'v-' + 'a' * 64, relation='dependent')

    @contextmanager
    def bounded_json_reader(self, maximum, parsed):
        @contextmanager
        def reader(store):
            with read_database(store) as db:
                def extract(raw, path):
                    size = len(raw.encode('utf-8'))
                    parsed.append(size)
                    self.assertLessEqual(size, maximum, 'Oversized candidate reached JSON parsing')
                    self.assertEqual(path, '$.format')
                    return json.loads(raw).get('format')
                db.create_function('json_extract', 2, extract)
                yield db
        with patch('optpilot.definition_relationships.read_database', reader), \
                patch('optpilot.definition_relationships._MAX_DEFINITION_BYTES', maximum):
            yield

    def test_candidate_byte_gate_precedes_json_parsing_for_both_relations(self):
        for relation, create in [('dependent', self.dependent), ('derived', self.derived)]:
            with self.subTest(relation=relation):
                create('large-' + relation + '-' + '界' * 1000)
                parsed = []
                with self.bounded_json_reader(1024, parsed):
                    with self.assertRaisesRegex(ValueError, 'byte budget'):
                        definition_relation_page(self.store, self.ref, relation=relation, limit=1)
                self.assertEqual(parsed, [])

    def test_late_oversized_member_does_not_invalidate_frozen_page_but_new_query_rejects(self):
        for relation, create in [('dependent', self.dependent), ('derived', self.derived)]:
            with self.subTest(relation=relation):
                first = create(relation + '-first')
                create(relation + '-second')
                page = definition_relation_page(self.store, self.ref, relation=relation, limit=1)
                create('large-late-' + relation + '-' + '界' * 1000)
                parsed = []
                with self.bounded_json_reader(1024, parsed):
                    rest = definition_relation_page(self.store, self.ref, relation=relation,
                                                    limit=1, cursor=page['next_cursor'])
                    self.assertEqual([item['ref'] for item in rest['definitions']], [first['ref']])
                    self.assertFalse(rest['has_more'])
                    with self.assertRaisesRegex(ValueError, 'byte budget'):
                        definition_relation_page(self.store, self.ref, relation=relation, limit=1)
                self.assertTrue(parsed)
