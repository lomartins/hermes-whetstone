import tempfile
import unittest
from pathlib import Path

from whetstone.memory import Memory, OwnerCapability

EDIT = dict(actor=OwnerCapability(), reason='fixture')


class RecallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.g = Memory(Path(tmp.name)/'data', owner_capability=EDIT['actor'])
        self.addCleanup(self.g.close)
        self.assertTrue(callable(getattr(self.g,'recall',None)), 'recall API is required')

    def node(self, label, **kw):
        return self.g.add_node('fact',label,**EDIT,**kw)

    def test_no_reinforcement_on_recall_or_replayed_evidence(self):
        a, b = self.node('Citrus'), self.node('Quartz')
        self.g.link(a,b,'uses',evidence='one',**EDIT)
        state = lambda: tuple(self.g.db.execute('SELECT weight,last_reinforced,evidence_count FROM edges').fetchone())
        original = state()
        for mode in ('graph','fts'):
            self.g.recall('Citrus',mode=mode)
        self.g.link(a,b,'uses',evidence='one',**EDIT)
        self.assertEqual(state(),original)
        self.g.link(a,b,'uses',evidence='two',**EDIT)
        self.assertGreater(state()[0],original[0])

    def test_fts_safe_query_and_alias(self):
        a = self.node('Coração de âmbar',aliases=['Peça única'])
        for q in ('coracao','"âmbar"','âmbar-OR-*','Peca unica','🧪âmbar','(coracao NOT 😀)'):
            with self.subTest(q=q):
                self.assertEqual(self.g.recall(q,mode='fts').items[0].node_id,a)
        self.assertFalse(self.g.recall('🧪').items)
        self.assertFalse(self.g.recall('no-match-zzzz').items)

    def test_path_privacy_and_explanation(self):
        a = self.node('Citrus',evidence='source-a')
        b = self.node('Hidden',sensitivity='sensitive')
        c = self.node('Quartz')
        self.g.link(a,b,'uses',**EDIT)
        self.g.link(b,c,'uses',**EDIT)
        self.assertEqual([i.node_id for i in self.g.recall('citrus',mode='graph').items],[a])
        r = self.g.recall('citrus',mode='graph',include_sensitive=True,session_id='session',actor=EDIT['actor'])
        self.assertEqual(next(i.path for i in r.items if i.node_id==c),[a,b,c])
        why = self.g.why(session_id='session')
        self.assertIn('not proof of influence',str(why))
        self.assertIn('source-a',str(why))

    def test_budget_status_and_confidence(self):
        a = self.node('Copper',body='ab'*1000)
        for mode in ('fts','graph'):
            r = self.g.recall('Copper',max_chars=18,mode=mode)
            self.assertLessEqual(sum(len(i.label)+len(i.body)+2 for i in r.items),18)
        self.g.retract(a,**EDIT)
        self.node('Copper',confidence=.05)
        self.assertFalse(self.g.recall('Copper').items)

    def test_fts_does_not_inherit_the_graph_visit_cap(self):
        for i in range(90):
            self.node(f'Lantern {i}')
        r=self.g.recall('Lantern',k=80,max_chars=5000,mode='fts')
        self.assertEqual(len(r.items),80)

    def test_decay_is_lazy_and_decisions_are_exempt(self):
        a=self.node('Lantern')
        b=self.g.add_node('decision','Quartz',**EDIT)
        c=self.node('Petal')
        self.g.link(a,b,'endorses',**EDIT)
        self.g.link(a,c,'mentions',**EDIT)
        self.g.db.execute('UPDATE edges SET last_reinforced=0')
        r=self.g.recall('Lantern',mode='graph')
        self.assertGreater(next(i.score for i in r.items if i.id==b),next(i.score for i in r.items if i.id==c))
        self.assertEqual([tuple(x) for x in self.g.db.execute('SELECT weight,last_reinforced FROM edges')],[(.5,0),(.5,0)])

    def test_hub_reports_hard_caps(self):
        a=self.node('Source')
        for i in range(150):
            self.g.link(a,self.node('Leaf '+str(i)),'points',**EDIT)
        r=self.g.recall('Source',mode='graph')
        self.assertTrue(r.truncated)
        self.assertLessEqual(r.visited,128)
        self.assertLessEqual(r.pushes,64)

    def test_purge_checkpoint_can_retry_after_concurrent_reader(self):
        a=self.node('privatefixturecheckpoint')
        with Memory(self.g.home, owner_capability=EDIT['actor']) as reader:
            reader.db.execute('BEGIN')
            reader.show(a)
            self.g.db.execute('PRAGMA busy_timeout=25')
            with self.assertRaisesRegex(RuntimeError,'checkpoint'):
                self.g.purge(a,**EDIT)
            reader.db.rollback()
        self.g.purge(a,**EDIT)
        self.assertEqual(sum(r['action']=='purge' for r in self.g.log()),1)
        for path in self.g.home.iterdir():
            self.assertNotIn(b'privatefixturecheckpoint',path.read_bytes())

    def test_purge_erases_bytes_and_audit_payloads(self):
        marker='secrettokenfixturezxqpb'
        a=self.g.add_node('fact',marker,body=marker,aliases=[marker+'alias'],evidence=marker+'source',actor=marker,reason=marker)
        b=self.node('Quartz')
        self.g.link(a,b,marker,evidence=marker+'edge',**EDIT)
        self.g.recall(marker,session_id=marker+'session')
        self.g.retract(a,actor=marker,reason=marker)
        self.g.purge(a,actor=marker,reason=marker)
        self.assertTrue(self.g.verify()['ok'])
        self.assertEqual(self.g.stats()['recalls'],0)
        self.assertEqual(self.g.stats()['evidence'],0)
        self.assertNotIn(marker,str(self.g.log()))
        for path in self.g.home.iterdir():
            self.assertNotIn(marker.encode(),path.read_bytes(),str(path))
