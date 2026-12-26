"""Offline regression checks for the single-school posting boundary."""

import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'huyou-login'), str(ROOT / 'school')]
CIRCLE = 'school'
ADMIN = '123'
TASK = 'default:anonymous:' + ADMIN


class AnonymousOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        env = patch.dict(os.environ, HUYOU_DATA_DIR=temp.name, HUYOU_SCHOOL='offline',
                         HUYOU_REGISTRY=str(Path(temp.name) / 'registry.sqlite3'),
                         HUYOU_USAGE_DB=str(Path(temp.name) / 'usage.sqlite3'),
                         HUYOU_WORK=temp.name, HUYOU_TENANTS=temp.name)
        env.start()
        cls.addClassCleanup(env.stop)
        global activity, manual_schedule, post_schedule, publication_queue, publisher, tasks
        import activity, manual_schedule, post_schedule, publication_queue, publisher, tasks

    def setUp(self):
        db = self.db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        self.session = Mock(uid=ADMIN, authorized=True)
        self.session.core.side_effect = AssertionError('No remote requests')
        access = patch.object(publication_queue.registry, 'access', return_value={'active': True})
        access.start()
        self.addCleanup(access.stop)
        db.executescript("""
            CREATE TABLE settings(circle TEXT,scope TEXT,value TEXT,PRIMARY KEY(circle,scope));
            CREATE TABLE events(circle TEXT,category TEXT,at INTEGER,detail TEXT);
        """)
        publisher.schema(db)
        manual_schedule.schema(db)
        self.now = int(datetime.datetime(2026, 1, 15, 21, tzinfo=post_schedule.TZ).timestamp())
        self.day = post_schedule.window('anonymous', self.now)[2]

    def put(self, name, data):
        self.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)', (CIRCLE, name, json.dumps(data)))

    def job(self, kind, state='scheduled', actor=ADMIN, payload=None, task=TASK):
        data = dict(kind=kind if payload is None else payload, board='b', scheduled_at=self.now,
                    material_source='src', content='图书馆的自习室有空位吗？', explicit_actor=True)
        raw = json.dumps(data)
        self.db.execute("INSERT INTO posting_queue VALUES('j',?,?,?,?,?,?,?,1,0)",
                        (CIRCLE, task, actor, self.day, kind, raw, state))
        return raw

    def test_configuration_and_legacy_plans(self):
        for request in ({'enabled': True}, {'normal_daily_limit': 1}, {'anonymous_use_admin': False}):
            with self.assertRaises(ValueError):
                activity.posting_save(self.db, CIRCLE, request)
        self.put('posting', {'enabled': True, 'anonymous_enabled': True, 'anonymous_use_admin': False})
        self.put('posting_next', {'at': self.now + 86400, 'fields': {'normal_daily_limit': 30}})
        config = activity.posting_form(self.db, CIRCLE)
        self.assertFalse(config['enabled'])
        self.assertFalse(config['anonymous_enabled'])
        self.assertEqual(config['normal_daily_limit'], 0)
        self.assertEqual(activity.plan(self.db, CIRCLE, [], self.now)['slots'], [])
        new, _ = activity.posting_save(self.db, CIRCLE, {'anonymous_enabled': True, 'anonymous_use_admin': True})
        self.assertTrue(new['anonymous_enabled'])
        self.assertFalse(new['enabled'])

    def test_no_nonanonymous_generation(self):
        for kind, actor, task in [('normal', ADMIN, TASK), ('anonymous', '999', TASK),
                                  ('anonymous', ADMIN, 'default:normal:123'), ('', ADMIN, TASK)]:
            with self.assertRaises(ValueError):
                publisher.generate(self.session, self.db, CIRCLE, task, None,
                                   explicit_actor=actor, explicit_kind=kind, force=True)
        with self.assertRaises(ValueError):
            tasks.handle(self.session, self.db, CIRCLE, {'action': 'create', 'kind': 'normal'})
        self.session.core.assert_not_called()

    def test_manual_actions_do_not_reclassify_old_drafts(self):
        raw = self.job('normal', state='pending_review')
        for action in ('send_now', 'approve'):
            with self.assertRaises(ValueError):
                publication_queue.handle(self.session, self.db, CIRCLE,
                                         {'id': 'j', 'actor': ADMIN, 'action': action, 'kind': 'anonymous'}, None)
        with self.assertRaises(ValueError):
            publication_queue.schedule(self.db, CIRCLE, 'j', session=self.session)
        self.assertEqual(self.db.execute("SELECT state,kind,value FROM posting_queue").fetchone(),
                         ('pending_review', 'normal', raw))
        self.assertEqual(publication_queue.handle(self.session, self.db, CIRCLE, {}, None)['items'][0]['kind'], 'normal')
        self.session.core.assert_not_called()

    def test_retry_and_reservation_ignore_normal_jobs(self):
        raw = self.job('normal')
        publication_queue._recover_due(self.db, CIRCLE, 'j', self.now, 'retry')
        self.assertIsNone(publication_queue._b2_replace_before_send(
            self.session, self.db, CIRCLE, 'j', TASK, json.loads(raw), 'reason', self.now, [], 0))
        self.assertFalse(post_schedule.reserve_submission(self.db, CIRCLE, 'normal', 'j', raw, self.now, actor=ADMIN))
        self.assertEqual(self.db.execute('SELECT state,value FROM posting_queue').fetchone(), ('scheduled', raw))
        self.session.core.assert_not_called()

    def test_manual_schedule_and_retries(self):
        with self.assertRaises(ValueError):
            manual_schedule.enqueue(self.db, CIRCLE, 1, 'normal', self.day, force=True)
        self.db.execute("""INSERT INTO manual_material_schedule(circle,material,kind,earliest_cycle,state,queue_id)
                           VALUES(?,1,'normal',?,'assigned','j')""", (CIRCLE, self.day))
        self.assertEqual(manual_schedule.settle(self.db, CIRCLE, 'j', 'rejected', self.day), 'ignored')
        self.assertEqual(manual_schedule.ready(self.db, CIRCLE, 'normal', self.day, 1), [])
        self.assertEqual(publication_queue.prepare_slots(
            self.session, self.db, CIRCLE, None, self.now, 'normal')['generated'], 0)
        self.session.core.assert_not_called()

    def test_dispatch_requires_consistent_job_and_authorized_admin(self):
        self.put('posting', {'anonymous_use_admin': True, 'anonymous_enabled': True})
        for kind, actor, payload, task, authorized in [
            ('normal', ADMIN, 'anonymous', TASK, True), ('anonymous', ADMIN, 'normal', TASK, True),
            ('anonymous', '222', 'anonymous', 'default:anonymous:222', True),
            ('anonymous', ADMIN, 'anonymous', 'default:normal:123', True),
            ('anonymous', ADMIN, 'anonymous', TASK, False),
        ]:
            self.db.execute('DELETE FROM posting_queue')
            self.session.authorized = authorized
            self.job(kind, actor=actor, payload=payload, task=task)
            for manual in (True, False):
                result = publication_queue._publish(self.session, self.db, CIRCLE, 'j', self.now, manual=manual)
                self.assertEqual(result['state'], 'paused')
        self.session.core.assert_not_called()

    def test_only_anonymous_boards_and_atomic_reservations(self):
        options = [{'boardId': str(index), 'anonymous': value} for index, value in enumerate([True, 1, 0, '0', False, None])]
        task = tasks.default_task(self.session, self.db, CIRCLE, ADMIN, 'anonymous', board_options=options)
        self.assertEqual(task['boards'], ['0', '1'])
        raw = self.job('anonymous')
        self.assertFalse(post_schedule.reserve_submission(self.db, CIRCLE, 'anonymous', 'j', raw, self.now, actor='222'))
        self.assertTrue(post_schedule.reserve_submission(self.db, CIRCLE, 'anonymous', 'j', raw, self.now, actor=ADMIN))
        self.assertFalse(post_schedule.reserve_submission(self.db, CIRCLE, 'anonymous', 'j', raw, self.now, actor=ADMIN))
        self.session.core.assert_not_called()

    def test_local_import_to_anonymous_draft_and_dispatch(self):
        import material_importer
        self.put('posting', {'anonymous_use_admin': True, 'anonymous_enabled': True})
        self.db.executescript("""
            CREATE TABLE personas(circle TEXT,identity TEXT,description TEXT,tags TEXT);
            CREATE TABLE knowledge(circle TEXT,id TEXT,question TEXT,answer TEXT,source TEXT,updated INTEGER);
        """)
        text = '图书馆哪一层的自习室比较安静？'
        material_importer.manual(self.db, CIRCLE, {'kind': 'anonymous', 'content': text})
        source, = self.db.execute('SELECT source FROM material_catalog').fetchone()
        boards = [{'boardId': 'b', 'boardName': '匿名交流', 'anonymous': True}]
        with patch.object(tasks, 'boards', return_value=boards), patch('time.time', return_value=self.now):
            draft = publisher.generate(self.session, self.db, CIRCLE, TASK, None, source_id=source,
                                       hold=True, force=True, explicit_actor=ADMIN, explicit_kind='anonymous')
            self.assertEqual(draft['state'], 'pending_review')
            uid = draft['id']
            scheduled = publication_queue.schedule(self.db, CIRCLE, uid, now=self.now, planned_at=self.now,
                                                    session=self.session)
            self.assertEqual(scheduled['state'], 'scheduled')
            self.session.core.assert_not_called()
            # Only this fake session receives the request. It cannot use the network.
            self.session.core.side_effect = [
                {'status': 100000, 'data': {'newFeedId': 'offline'}},
                {'data': {'sourceFeed': {'circleId': CIRCLE, 'boardId': 'b', 'anonymous': True}}},
            ]
            with patch.object(publication_queue.anonymous_identity, 'refresh_admin', return_value=True):
                result = publication_queue._publish(self.session, self.db, CIRCLE, uid, self.now, manual=True)
            self.assertEqual(result['state'], 'verified')
            sent = [c for c in self.session.core.call_args_list if c.kwargs.get('post')]
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0].args[1]['anonymous'], '1')
            self.assertEqual(sent[0].args[1]['user_id'], ADMIN)
            self.assertNotIn('bump_user_id', sent[0].args[1])


if __name__ == '__main__':
    def offline(event, args):
        if event in ('socket.connect', 'socket.getaddrinfo', 'urllib.Request', 'subprocess.Popen', 'os.system'):
            raise PermissionError('Offline tests only')

    sys.addaudithook(offline)
    unittest.main()
