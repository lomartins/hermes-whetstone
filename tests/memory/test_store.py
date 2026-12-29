import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from whetstone import memory

OWNER = dict(actor=memory.OwnerCapability(), reason='synthetic fixture')


def write_batch(home, ident):
    with memory.Memory(home, owner_capability=OWNER['actor']) as graph:
        for i in range(12):
            graph.add_node('fact', f'batch {ident} item {i}', **OWNER)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(memory, 'Memory'), 'public graph API is required')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'graph'
        self.g = memory.Memory(self.home, owner_capability=OWNER['actor'])
        self.addCleanup(self.g.close)

    def test_node_permissions_and_audit(self):
        key = self.g.add_node('decision', 'Use quartz', evidence={'source_ref': 'fixture'}, **OWNER)
        self.assertEqual(self.g.show(key)['label'], 'Use quartz')
        self.assertTrue(self.g.verify()['ok'])
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        for path in self.home.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for statement in ('DELETE FROM events', "UPDATE events SET reason='x'", 'DELETE FROM event_headers'):
            with self.assertRaises(sqlite3.DatabaseError):
                self.g.db.execute(statement)

    def test_no_replacement_of_immutable_headers(self):
        self.g.add_node('fact','Cedar',**OWNER)
        with self.assertRaises(sqlite3.DatabaseError):
            self.g.db.execute('INSERT OR REPLACE INTO event_headers SELECT * FROM event_headers')

    def test_verify_reports_malformed_event_instead_of_crashing(self):
        self.g.add_node('topic','Quartz',**OWNER)
        self.g.db.execute('DROP TRIGGER payload_update')
        self.g.db.execute("UPDATE event_payloads SET after_json='broken'")
        self.assertFalse(self.g.verify()['ok'])

    def test_verify_detects_fts_drift_and_orphan_evidence(self):
        a=self.g.add_node('fact','Cedar',evidence='test-evidence',**OWNER)
        self.g.db.execute("INSERT INTO node_fts(node_fts,rowid,label,body,aliases) SELECT 'delete',rowid,label,body,aliases FROM nodes WHERE id=?",(a,))
        self.g.db.execute("UPDATE evidence SET target_id='missing'")
        errors=self.g.verify()['errors']
        self.assertIn('FTS drift',errors)
        self.assertIn('orphan evidence',errors)

    def test_concurrent_first_open_and_writes(self):
        home = self.home.parent / 'concurrent'
        ctx = multiprocessing.get_context('spawn')
        ps = [ctx.Process(target=write_batch, args=(home, i)) for i in range(4)]
        for p in ps:
            p.start()
        for p in ps:
            p.join(25)
            self.assertEqual(p.exitcode, 0)
        with memory.Memory(home, owner_capability=OWNER['actor']) as graph:
            self.assertEqual(graph.stats()['nodes'], 48)
            self.assertEqual(graph.stats()['events'], 48)
            self.assertTrue(graph.verify()['ok'])

    def test_old_sqlite_is_refused_before_creating_a_database(self):
        home = Path(self.tmp.name) / 'old'
        with patch.object(sqlite3, 'sqlite_version_info', (3, 46, 0)):
            with self.assertRaisesRegex(RuntimeError, r'SQLite 3\.46\.1'):
                memory.Memory(home, owner_capability=OWNER['actor'])
        self.assertEqual(list(home.rglob('*.db*')) if home.exists() else [], [])

    def test_correct_and_retract_exclude_stale_versions(self):
        a = self.g.add_node('topic', 'Copper', **OWNER)
        b = self.g.correct(a, 'new body', **OWNER)
        self.assertEqual(self.g.show(a,include_sensitive=True,actor=OWNER['actor'])['superseded_by'], b)
        for mode in ('fts','graph'):
            self.assertEqual([i.node_id for i in self.g.recall('Copper',mode=mode).items],[b])
        self.g.retract(b, **OWNER)
        self.assertFalse(self.g.recall('Copper').items)
        self.assertTrue(self.g.verify()['ok'])
