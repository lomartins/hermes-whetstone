import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from whetstone import memory


class SecurityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_origin_and_edit_authority_survive_reopen(self):
        cap = memory.OwnerCapability()
        owner = dict(actor=cap, reason='fixture')
        model = dict(actor='extractor', reason='fixture')
        with memory.Memory(self.root, owner_capability=cap) as g:
            a = g.add_node('fact', 'Quartz', **owner)
            b = g.add_node('fact', 'Quartz', confidence=1, **model)
            with self.assertRaises(ValueError):
                g.add_node('decision', 'Other token', actor=memory.OwnerCapability(), reason='fixture')
        with memory.Memory(self.root, owner_capability=cap) as g:
            for action in (lambda: g.correct(a, 'new', **model), lambda: g.retract(a, **model), lambda: g.purge(a, **model)):
                with self.assertRaises(ValueError): action()
            for src, dst in [(a,b), (b,a)]:
                with self.assertRaises(ValueError): g.link(src, dst, 'near', **model)
            self.assertEqual(g.show(a)['origin'], 'owner')
            self.assertEqual(g.show(b)['origin'], 'inferred')
            self.assertLess(g.show(b)['confidence'], 1)
            b2 = g.correct(b, 'new', **owner)
            with self.assertRaises(ValueError): g.purge(b, **model)
            self.assertEqual(g.show(b2)['origin'], 'owner')

    def test_inference_cannot_crowd_out_matching_owner(self):
        cap = memory.OwnerCapability()
        with memory.Memory(self.root, owner_capability=cap) as g:
            a = g.add_node('fact', 'Copper quartz', confidence=.3, actor=cap, reason='fixture')
            for i in range(20):
                g.add_node('fact', 'Quartz', str(i), confidence=1, actor='model', reason='fixture')
            for mode in ('graph','fts'):
                r = g.recall('Quartz', k=2, mode=mode)
                self.assertEqual(r.items[0].id, a)
                self.assertGreater(r.items[0].score, r.items[1].score)
                self.assertIn('[inferred fact]', r.text)
                self.assertEqual(r.items[1].origin, 'inferred')
                self.assertLessEqual(len(g.recall('Quartz', mode=mode, max_chars=75).text), 75)

    def test_why_show_log_hide_sensitive_paths_and_retracted_content(self):
        cap = memory.OwnerCapability()
        edit = dict(actor=cap, reason='synthetic')
        reveal = dict(include_sensitive=True, actor=cap)
        marker = 'privatevioletfixture'
        with memory.Memory(self.root, owner_capability=cap) as g:
            a = g.add_node('topic', 'Anchor', **edit)
            b = g.add_node('fact', marker, marker, aliases=[marker], evidence=marker, sensitivity='sensitive', **edit)
            c = g.add_node('topic', 'Petal', **edit)
            g.link(a,b,'near', evidence=marker, **edit)
            g.link(b,c,'near', evidence=marker, **edit)
            # The session name is caller-controlled and can itself repeat a private label.
            r = g.recall('Anchor', include_sensitive=True, session_id=marker, actor=cap)
            for result in [g.why(recall_id=r.recall_id), g.show(b), g.log()]:
                self.assertNotIn(marker, json.dumps(result))
            for query in [g.why, lambda **kw: g.show(b, **kw), g.log]:
                self.assertIn(marker, json.dumps(query(**reveal)))
                with self.assertRaises(ValueError): query(include_sensitive=True)
            self.assertNotIn(marker, str(g.why(node_id=c)))
            d = g.add_node('fact', 'Lilac', 'oldfixturebody', **edit)
            g.recall('Lilac')
            g.retract(d, **edit)
            for query in [lambda **kw: g.show(d, **kw), g.why, g.log]:
                self.assertNotIn('oldfixturebody', str(query()))
                self.assertIn('oldfixturebody', str(query(**reveal)))

    def test_home_never_uses_cwd(self):
        from contextlib import chdir
        with chdir(self.root), patch.dict(os.environ, {'HOME': str(self.root)}, clear=True):
            for var in ('HERMES_HOME', 'WHETSTONE_HOME', 'explicit'):
                for invalid in ('', '.', 'relative'):
                    with self.subTest(var=var, invalid=invalid), patch.dict(os.environ, {} if var=='explicit' else {var:invalid}):
                        with self.assertRaises(ValueError):
                            with memory.Memory(invalid if var=='explicit' else None): pass
            self.assertEqual(list(self.root.iterdir()), [])
            for var in ('HERMES_HOME','WHETSTONE_HOME','explicit'):
                with patch.dict(os.environ, {} if var=='explicit' else {var:'~/private'}):
                    with memory.Memory('~/private' if var=='explicit' else None) as graph:
                        expected = self.root/'private'
                        self.assertEqual(graph.home, expected/'plugin-data'/'whetstone' if var=='HERMES_HOME' else expected)

    def test_purge_chain_from_each_version_erases_every_live_file(self):
        edit = dict(actor=memory.OwnerCapability(), reason='synthetic')
        markers = ['quartzfixturealpha', 'mauvefixturebeta', 'violetfixturegamma']
        for index in range(3):
            with self.subTest(index=index), memory.Memory(self.root/str(index), owner_capability=edit['actor']) as g:
                ids = [g.add_node('fact', 'Orbit', markers[0], aliases=['alias'+markers[0]], evidence=markers[0], **edit)]
                for marker in markers[1:]:
                    g.recall('Orbit', session_id=markers[0])
                    ids.append(g.correct(ids[-1], marker, **edit))
                g.recall('Orbit', session_id=markers[-1])
                def files():
                    return {f.name:f.read_bytes() for f in g.home.rglob('*') if f.is_file()}
                before = files()
                for marker in markers:
                    self.assertTrue(any(marker.encode() in data for data in before.values()))
                count = g.purge(ids[index], **edit)
                for name, data in files().items():
                    for marker in markers:
                        self.assertFalse(marker.encode() in data, (index, name, marker))
                self.assertEqual(count, 3)
                self.assertEqual(g.stats()['recalls'], 0)
                self.assertTrue(g.verify()['ok'])

    def test_both_secure_delete_modes_enabled(self):
        with memory.Memory(self.root) as g:
            for db in (g.db, g.logs):
                self.assertEqual(db.execute('PRAGMA secure_delete').fetchone()[0], 1)
            self.assertEqual([r[0] for r in g.db.execute("SELECT v FROM node_fts_config WHERE k='secure-delete'")], [1])

    def test_owner_string_is_not_authority(self):
        with memory.Memory(self.root) as g:
            with self.assertRaises(ValueError):
                g.add_node('decision', 'Quartz', actor='owner', reason='fixture')
            self.assertEqual(g.stats()['events'], 0)


