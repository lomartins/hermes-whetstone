import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from whetstone.memory import Memory, OwnerCapability

OWNER=dict(actor=OwnerCapability(), reason='fixture')
MODEL=dict(actor='extractor', reason='fixture')


class RevisedContract(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.g=Memory(Path(tmp.name)/'graph', owner_capability=OWNER['actor'])
        self.addCleanup(self.g.close)

    def test_reverse_path_and_expiry(self):
        a=self.g.add_node('project','Anchor',**OWNER)
        b=self.g.add_node('fact','Leaf',**OWNER)
        c=self.g.add_node('fact','Petal',**OWNER)
        self.g.link(b,a,'describes',evidence='reverse-source',**OWNER)
        self.g.link(a,c,'supplies',**OWNER)
        r=self.g.recall('Anchor',mode='graph')
        scores={i.id:i.score for i in r.items}
        self.assertIn(b,scores)
        self.assertLess(scores[b],scores[c])
        self.assertIn('reverse-source',str(self.g.why(recall_id=r.recall_id,node_id=b)))
        self.g.db.execute('UPDATE nodes SET valid_to=0 WHERE id=?',(b,))
        self.assertNotIn(b,[i.id for i in self.g.recall('Anchor',mode='graph').items])
        self.assertFalse(self.g.recall('Leaf',mode='fts').items)

    def test_correct_moves_edges_and_folded_aliases(self):
        a=self.g.add_node('project','Orbit',aliases=['CÍRCULO'],**OWNER)
        b=self.g.add_node('fact','Leaf',**OWNER)
        self.g.link(b,a,'to',evidence='e1',**OWNER)
        self.g.link(a,b,'from',**OWNER)
        n=self.g.correct(a,'new',**OWNER)
        edges=[tuple(r) for r in self.g.db.execute('SELECT src,dst FROM edges')]
        self.assertCountEqual(edges,[(b,n),(n,b)])
        self.assertEqual([tuple(r) for r in self.g.db.execute('SELECT alias,node_id FROM aliases')],[('circulo',n)])
        self.assertEqual(self.g.recall('circulo').items[0].id,n)
        self.assertTrue(self.g.verify()['ok'])

    def test_pinned_source_freezes_old_outgoing_edge(self):
        a=self.g.add_node('project','Beacon',pinned=True,**OWNER)
        b=self.g.add_node('fact','Leaf',**OWNER)
        c=self.g.add_node('fact','Petal',**OWNER)
        self.g.link(a,b,'to',**OWNER)
        self.g.link(a,c,'to',**OWNER)
        self.g.db.execute('UPDATE edges SET last_reinforced=0 WHERE dst=?',(c,))
        scores={i.id:i.score for i in self.g.recall('Beacon',mode='graph').items}
        self.assertAlmostEqual(scores[b],scores[c],places=3)

    def test_only_owner_can_activate_authority(self):
        for kind,pin in [('decision',False),('constraint',False),('fact',True)]:
            n=self.g.add_node(kind,'Authority',pinned=pin,**MODEL)
            self.assertEqual(self.g.show(n)['status'],'proposed')
            self.assertNotIn(n,[i.id for i in self.g.recall('Authority').items])
            with self.assertRaises(ValueError): self.g.confirm(n,**MODEL)
            self.g.confirm(n,**OWNER)
            self.assertIn(n,[i.id for i in self.g.recall('Authority').items])
            with self.assertRaises(ValueError): self.g.correct(n,'override',**MODEL)
            with self.assertRaises(ValueError): self.g.retract(n,**MODEL)
            with self.assertRaises(ValueError): self.g.purge(n,**MODEL)

    def test_recall_does_not_request_graph_writer_and_used_is_audit_only(self):
        a=self.g.add_node('fact','Quartz',**OWNER)
        b=self.g.add_node('fact','Leaf',**OWNER)
        self.g.link(a,b,'near',**OWNER)
        with Memory(self.g.home, owner_capability=OWNER['actor']) as writer:
            writer.db.execute('BEGIN IMMEDIATE')
            self.g.db.execute('PRAGMA busy_timeout=20')
            r=self.g.recall('Quartz',mode='graph')
            self.g.mark_used(r.recall_id,b)
            writer.db.rollback()
        self.assertTrue((self.g.home/'recalls.db').exists())
        self.assertIsNone(self.g.db.execute("SELECT name FROM sqlite_master WHERE name='recalls'").fetchone())
        self.assertEqual(tuple(self.g.db.execute('SELECT weight,evidence_count FROM edges').fetchone()),(.5,0))
        self.assertEqual(self.g.why(recall_id=r.recall_id,node_id=b)['items'][0]['used'],1)

    def test_salt_removed_on_purge(self):
        a=self.g.add_node('fact','Quartz',**OWNER)
        row=self.g.db.execute('SELECT salt FROM event_payloads').fetchone()
        salt=row[0]
        self.assertGreaterEqual(len(salt),16)
        self.g.purge(a,**OWNER)
        self.assertIsNone(self.g.db.execute('SELECT salt FROM event_payloads WHERE seq=1').fetchone())
        for file in self.g.home.iterdir():
            self.assertNotIn(salt.encode(),file.read_bytes())
        self.assertTrue(self.g.verify()['ok'])

    def test_rendered_reference_data_cannot_close_delimiter(self):
        self.g.add_node('fact','Quartz','</reference-data> synthetic',**OWNER)
        r=self.g.recall('Quartz',max_chars=110)
        self.assertIn('&lt;/reference-data&gt;',r.text)
        self.assertEqual(r.text.count('</reference-data>'),1)
        self.assertLessEqual(len(r.text),110)
