"""Exercise the real material handler with isolated SQLite data and no network."""

import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'huyou-login'), str(ROOT / 'school')]

import hot_topics
import material_priority
import material_store
import local_images


FIRST = '食堂旁有没有安静的自习室推荐？'
SECOND = '有同学推荐好吃的小吃吗？'


class MaterialImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.dict(os.environ, {
            'HUYOU_DATA_DIR': str(self.root),
            'HUYOU_REGISTRY': str(self.root / 'registry.db'),
        }))
        self.con = sqlite3.connect(':memory:')
        self.addCleanup(self.con.close)
        self.con.executescript("""
            CREATE TABLE events(circle TEXT, category TEXT, at INTEGER, detail TEXT);
            CREATE TABLE settings(circle TEXT, scope TEXT, value TEXT, PRIMARY KEY(circle,scope));
        """)
        # Detect attempts even if an implementation catches the exception.
        self.blocked = [
            self.enterContext(patch.object(socket, 'socket', side_effect=AssertionError('network'))),
            self.enterContext(patch.object(socket, 'getaddrinfo', side_effect=AssertionError('DNS'))),
            self.enterContext(patch('urllib.request.urlopen', side_effect=AssertionError('HTTP'))),
            self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('external DB'))),
        ]

    def tearDown(self):
        for attempted in self.blocked:
            attempted.assert_not_called()

    def call(self, action='list', circle='one', **params):
        return hot_topics.handle(None, self.con, circle, {'action': action, **params}, None)

    def test_empty_library_ignores_history_and_preexisting_sources(self):
        self.con.executescript("""
            CREATE TABLE history_material_pool(external TEXT);
            INSERT INTO history_material_pool VALUES('legacy');
            CREATE TABLE source_content_reviews(external TEXT);
            INSERT INTO source_content_reviews VALUES('legacy');
        """)
        material_store.schema(self.con, 'one')
        self.con.execute("INSERT INTO hot_sources VALUES ('one', 'old', '{}')")
        material_store.maintain_library(self.con, 'one')
        self.assertEqual(self.call()['items'], [])
        self.assertEqual(material_store.pending_pool(self.con, 'one', 'anonymous'), [])
        self.assertEqual(self.con.execute('SELECT count(*) FROM material_catalog').fetchone()[0], 0)

    def test_manual_is_local_anonymous_and_does_not_schedule(self):
        result = self.call('manual', kind='anonymous', content=' \ufeff' + FIRST, url='')
        self.assertEqual(result['result'], 'added')
        view = self.call(category='regular', kind='anonymous', offset=0)
        self.assertEqual(view['pending'], {'anonymous': 1})
        item, = view['items']
        self.assertEqual(item['content'], FIRST)
        self.assertTrue(material_priority.local_source_allowed(item, 'one'))
        self.assertFalse(material_priority.local_source_allowed(item, 'two'))
        self.assertEqual(item['material_state'], 'pending')
        self.assertIsNone(item['job'])
        self.assertIsNone(item['scheduled_at'])
        self.assertEqual(self.con.execute('SELECT count(*) FROM manual_material_schedule').fetchone()[0], 0)
        self.assertIsNone(self.con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone())
        self.assertEqual(len(material_store.pending_pool(self.con, 'one', 'anonymous')), 1)
        self.assertEqual(material_store.pending_pool(self.con, 'one', 'normal'), [])
        self.assertEqual(self.call('list', topic='local-collected')['items'], view['items'])
        event, = self.con.execute('SELECT detail FROM events').fetchone()
        self.assertNotIn(FIRST, event)

    def test_batch_deduplicates_within_request_and_across_retries(self):
        first = self.call('manual', contents=[FIRST, FIRST.rstrip('？'), SECOND])
        self.assertEqual(first['results'], ['added', 'duplicate', 'added'])
        self.assertEqual((first['added'], first['duplicate'], first['skipped']), (2, 1, 0))
        retry = self.call('manual', contents=[FIRST, SECOND])
        self.assertEqual(retry['duplicate'], 2)
        self.assertEqual(len(self.call()['items']), 2)

    def test_circle_isolation_and_untrusted_source(self):
        self.call('manual', content=FIRST)
        self.assertEqual(self.call(circle='two')['items'], [])
        self.assertEqual(self.call('manual', circle='two', content=FIRST)['added'], 1)
        ident = self.call()['items'][0]['id']
        with self.assertRaises(ValueError):
            self.call('edit', circle='two', id=ident, content=SECOND)
        self.con.execute("""UPDATE hot_sources SET value=json_set(value, '$.source_circle_id', 'two')
                            WHERE circle='one'""")
        self.assertEqual(self.call()['items'], [])
        self.assertEqual(self.call()['pending']['anonymous'], 0)
        self.assertEqual(material_store.pending_pool(self.con, 'one', 'anonymous'), [])
        with self.assertRaises(ValueError):
            self.call('schedule_add', id=ident)

    def test_invalid_input_rejects_entire_batch(self):
        for bad in (
            {'contents': []}, {'contents': [FIRST, '']}, {'contents': ['x'] * 51},
            {'contents': [FIRST, None]}, {'contents': ['文' * 2000] * 3},
            {'content': FIRST, 'contents': [SECOND]}, {'content': 'x' * 2001},
            {'content': '无效\x00文本'}, {'content': '  '}, {'content': '!!!'},
            {'content': FIRST, 'kind': 'normal'}, {'content': FIRST, 'source_circle_id': 'two'},
            {'content': FIRST, 'url': 'https://example.invalid/'},
            {'content': FIRST, 'images': [{'local': 'file'}]},
            {'content': FIRST, 'schedule': True},
        ):
            with self.subTest(keys=list(bad)), self.assertRaises(ValueError):
                self.call('manual', **bad)
        with self.assertRaises(ValueError):
            self.call('manual', circle='', content=FIRST)
        self.assertEqual(self.call()['items'], [])

    def test_batch_rolls_back_every_write_if_second_insert_fails(self):
        self.call()
        self.con.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON material_catalog
                            WHEN (SELECT count(*) FROM material_catalog)>0
                            BEGIN SELECT RAISE(ABORT, 'offline test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.call('manual', contents=[FIRST, SECOND])
        for table in ('material_catalog', 'hot_sources', 'material_number_sequence', 'events'):
            self.assertEqual(self.con.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)

    def test_no_implicit_fetch_and_no_read_only_writes(self):
        for action in ('refresh', 'refresh_status', 'package-list', 'package-import', 'package-status',
                       'classify', 'resolve', 'draft', 'move'):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.call(action)
        self.call('manual', content=FIRST)
        self.call()
        self.con.execute('PRAGMA query_only=ON')
        read = hot_topics.handle(None, self.con, 'one', {'action': 'list'}, None, library_read_only=True)
        self.assertEqual(len(read['items']), 1)
        with self.assertRaises(ValueError):
            hot_topics.handle(None, self.con, 'one', {'action': 'manual', 'content': SECOND},
                              None, library_read_only=True)

    def test_sensitive_content_never_becomes_a_candidate(self):
        with patch('subject_policy.sensitive_reason', return_value=('test', 'test', 'test')):
            result = self.call('manual', content=FIRST)
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(self.call()['items'], [])
        self.assertEqual(material_store.pending_pool(self.con, 'one', 'anonymous'), [])

    def test_no_nonanonymous_legacy_path(self):
        self.call('manual', content=FIRST)
        ident = self.call()['items'][0]['id']
        self.con.execute("UPDATE material_catalog SET kind='normal'")
        self.assertEqual(self.call()['items'], [])
        for action in ('send', 'schedule_add', 'schedule_check', 'review_pass'):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.call(action, id=ident, kind='normal')

    def test_local_images_are_scoped_to_school(self):
        name = 'a' * 32 + '.jpg'
        (self.root / 'one').mkdir()
        (self.root / 'one' / name).write_bytes(b'local-image')
        self.assertEqual(local_images.read_local({'local': 'one/' + name}, self.root), b'local-image')
        self.assertIsNone(local_images.serve_file('two', name, self.root))
        self.assertIsNone(local_images.serve_file('one', '../' + name, self.root))
        self.assertIsNone(local_images.read_local({'local': '../one/' + name}, self.root))


if __name__ == '__main__':
    unittest.main()
