import json
import subprocess
import tempfile
import unittest
from pathlib import Path


class PrivacyTests(unittest.TestCase):
    def test_closed_and_redacted_output(self):
        from whetstone.improver.privacy import check

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertEqual(check('safe', home=home)[0].rule, 'denylist_unavailable')
            deny = home / 'denylist.txt'
            deny.write_text('# comment only\n')
            self.assertEqual(check('safe', home=home)[0].rule, 'denylist_empty')
            deny.write_text('Sýnthetic Alias\n')
            self.assertFalse(check('a harmless sentence', home=home))
            hits = check('unrelated\nSYN\u200b-THE-TIC.a-l-i-a-s\n', home=home)
            self.assertEqual((hits[0].rule, hits[0].location), ('denylist', 'text:2'))
            self.assertNotIn('alias', repr(hits).casefold())

    def test_generic_detectors(self):
        from whetstone.improver.privacy import check

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'denylist.txt').write_text('Fixture Private Alias\n')
            samples = {
                'home_path': '/ HÓ' + 'ME /somebody/folder', 'email': 'test [at]' + ' mail [dot] invalid',
                'phone': '+55 (11) ' + '98888-' + '7777', 'cpf': '123.456.' + '789-01',
                'key': '-----BEGIN ' + 'PRIVATE KEY-----', 'token': 'g-h-p_' + 'x'*36,
                'ip_address': ' . '.join(map(str, (192, 168, 1, 42))),
                'tailnet_host': 'node . ts ' + '. net',
                'session_id': ' - '.join(('20260601', '130055', 'a1b2c3')),
            }
            for rule, text in samples.items():
                with self.subTest(rule=rule):
                    self.assertIn(rule, {hit.rule for hit in check(text, home=home)})

    def test_git_index_and_metadata_allow_only_configured_identity(self):
        from whetstone.improver.privacy import check

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / 'repo'
            home = root / 'private'
            repo.mkdir()
            home.mkdir()
            (home / 'denylist.txt').write_text('Never Publish This Fixture\n')

            def git(*args):
                subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)

            git('init')
            email = 'public' + '@' + 'example.invalid'
            git('config', 'user.name', 'Synthetic Display')
            git('config', 'user.email', email)
            (home / 'public-identity.json').write_text(json.dumps({'name': 'Synthetic Display', 'email': email}))
            author = f'Synthetic Display <{email}>'
            self.assertFalse(check(home=home, repo=repo, commit_metadata=f'author {author} 1 +0000\ncommitter {author} 1 +0000\n\nSynthetic summary\n'))
            self.assertTrue(check(home=home, repo=repo, commit_metadata=f'author {author} 1 +0000\n\nCopied email {email}\n'))
            (repo / 'fixture.txt').write_text(email)
            git('add', 'fixture.txt')
            (repo / 'fixture.txt').write_text('currently clean')
            self.assertTrue(check(home=home, repo=repo, staged=True))
            self.assertFalse(check(home=home, files=repo / 'fixture.txt'))
            (repo / 'bad').symlink_to('/nowhere')
            self.assertIn('unsafe_file', [hit.rule for hit in check(home=home, files=repo)])

    def test_issue_requires_trusted_owner_or_label_event(self):
        from whetstone.improver.privacy import issue_digest, issue_may_start

        fake = {'event':'labeled','actor':{'login':'other'},'label':{'name':'approved'}}
        real = {'event':'labeled','actor':{'login':'OWNER'},'label':{'name':'approved'}, 'created_at':'2025-01-01T12:00:00Z'}
        removed = {'event':'unlabeled','actor':{'login':'other'},'label':{'name':'approved'}}
        self.assertFalse(issue_may_start('other','owner',['approved'],[fake]))
        self.assertFalse(issue_may_start('owner','owner',[],[]))
        approved = dict(title='a', body='b', approved_digest=issue_digest('a', 'b'), edited_at=None)
        self.assertTrue(issue_may_start('other','owner',['approved'],fetch_page=lambda _: ([fake,real], None), **approved))
        self.assertFalse(issue_may_start('other','owner',['approved'],fetch_page=lambda _: ([real,removed,fake], None), **approved))
        self.assertFalse(issue_may_start('other','owner',['approved'],[]))
