import base64
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from whetstone.improver.privacy import check, issue_digest, issue_may_start
from whetstone.improver.publish import Destination, Publication, publish


class GateBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / 'private'
        self.home.mkdir()
        (self.home / 'denylist.txt').write_text('fixturezone.invalid\nAmber Heron\n')
        self.identity = dict(name='Synthetic Committer', email='writer' + chr(64) + 'example.invalid')
        (self.home / 'public-identity.json').write_text(json.dumps(self.identity))
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', self.identity['name'])
        self.git('config', 'user.email', self.identity['email'])

    def git(self, *args, **kwargs):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], **kwargs).decode().strip()

    def test_commit_api_scans_changed_blobs(self):
        (self.repo / 'note.txt').write_text('Amber Heron')
        self.git('add', 'note.txt')
        self.git('-c', 'commit.gpgsign=false', 'commit', '-qm', 'docs: add note')
        self.assertTrue(any(h.rule == 'denylist' for h in check(home=self.home, repo=self.repo, commits=['HEAD'])))

    def test_staged_scan_ignores_ambient_git_index(self):
        (self.repo / 'public.txt').write_text('ordinary text')
        self.git('add', 'public.txt')
        alternate = self.root / 'alternate-index'
        shutil.copyfile(self.repo / '.git' / 'index', alternate)
        (self.repo / 'private.txt').write_text('Amber Heron')
        self.git('add', 'private.txt')
        with patch.dict(os.environ, {'GIT_INDEX_FILE': str(alternate)}):
            self.assertTrue(any(h.rule == 'denylist' for h in check(home=self.home, repo=self.repo, staged=True)))

    def test_staged_scan_reads_removed_blob_without_diff_attributes(self):
        (self.repo / 'note.txt').write_text('Amber Heron')
        self.git('add', '.')
        self.git('-c', 'commit.gpgsign=false', 'commit', '-qm', 'docs: add note')
        (self.repo / '.git' / 'info' / 'attributes').write_text('* -diff\n')
        self.git('rm', '-q', 'note.txt')
        self.assertTrue(any(h.rule == 'denylist' for h in check(home=self.home, repo=self.repo, staged=True)))

    def test_padded_short_base64_and_markdown_variants(self):
        mail = 'fixture' + chr(64) + 'outside.invalid'
        private_key = '-' * 5 + 'BEGIN OPENSSH PRIVATE KEY' + '-' * 5
        cases = ['=' + base64.b64encode(private_key.encode()).decode() + '==',
                 base64.b64encode(mail.encode()).decode(), mail.replace('@', r'\@').replace('.', r'\.'),
                 'fixturezone [dot] invalid', '&#46;'.join(('192', '168', '1', '5')),
                 '— ' + 'Amber Heron'.replace('A', r'\x41'),
                 '— ' + 'Ámber Heron'.encode('utf-7').decode()]
        for i, text in enumerate(cases):
            with self.subTest(case=i):
                self.assertTrue(check(text, home=self.home))

    def test_additional_text_encodings_reach_all_rules(self):
        email = 'fixture' + chr(64) + 'outside.invalid'
        encoded = base64.b64encode(('public words ' * 5 + email).encode()).decode()
        cases = (base64.b32encode(email.encode()).decode(), '=41mber Heron',
                 '\n'.join(textwrap.wrap(encoded, 76)),
                 base64.b64encode(zlib.compress(email.encode())).decode())
        for i, text in enumerate(cases):
            with self.subTest(case=i):
                self.assertTrue(check(text, home=self.home))

    def test_external_scanner_checks_filenames(self):
        with patch('whetstone.improver.privacy.external', side_effect=lambda b: 'external' if b == b'file-fixture' else None):
            hits = check(home=self.home, payloads=[('file-fixture', b'ordinary text')], external_scan=True)
        self.assertIn('external', [hit.rule for hit in hits])

    def test_documentation_data_remains_scannable(self):
        cases = ('arr[::2], items[1::2], xs[a::b]', '-' * 120, '_' * 120, 'f' * 128,
                 str(10**9), str(2**31-1), str(2**32-1), str(17*10**8), str(10**10),
                 '.'.join(('127', '0', '0', '1')), '::1', '.'.join(('192', '0', '2', '1')),
                 '2001:db8::1', 'user' + chr(64) + 'example.com')
        for i, text in enumerate(cases):
            with self.subTest(case=i):
                self.assertEqual(check(text, home=self.home), [])

    def test_issues_require_host_authorization(self):
        sent = []
        result = publish(Publication('issue', title='Example', body='Ordinary text'), home=self.home,
                         destination=Destination('https://example.com/repo'),
                         transport=sent.append, verify=lambda _: True, authorize=lambda *_: False)
        self.assertFalse(result['published'])
        self.assertFalse(sent)

    def test_late_edit_cannot_be_pinned_by_first_observer(self):
        title, body = 'Docs', 'Edited after approval'
        event = {'event': 'labeled', 'actor': {'login': 'owner'}, 'label': {'name': 'approved'},
                 'created_at': '2025-01-01T12:00:00Z'}
        self.assertFalse(issue_may_start('outside', 'owner', ['approved'], title=title, body=body,
                                         approved_digest=issue_digest(title, body), edited_at='2025-01-01T12:00:01Z',
                                         fetch_page=lambda _: ([event], None)))

    def test_reads_later_page_and_refuses_equal_edit_timestamp(self):
        title, body = 'Docs', 'Owner approved this revision'
        stamp = '2025-01-01T12:00:00Z'
        add = {'event': 'labeled', 'actor': {'login': 'owner'}, 'label': {'name': 'approved'}, 'created_at': stamp}
        remove = {**add, 'event': 'unlabeled'}
        pages = []

        def fetch(cursor):
            pages.append(cursor)
            return ([add], 'next') if cursor is None else ([remove], None)

        kwargs = dict(title=title, body=body, approved_digest=issue_digest(title, body))
        self.assertFalse(issue_may_start('outside', 'owner', ['approved'], fetch_page=fetch, edited_at=None, **kwargs))
        self.assertEqual(pages, [None, 'next'])
        self.assertTrue(issue_may_start('owner', 'owner', ['approved'], fetch_page=lambda _: ([add], None), edited_at=None, **kwargs))
        self.assertFalse(issue_may_start('owner', 'owner', ['approved'], fetch_page=lambda _: ([add], None), edited_at=stamp, **kwargs))
        self.assertFalse(issue_may_start('owner', 'owner', ['approved'], fetch_page=lambda _: ([add], None), **kwargs))

    def test_bot_needs_a_record_for_this_issue_and_revision(self):
        title, body = 'Docs', 'Approved text'
        kwargs = dict(title=title, body=body, issue_id='public/repo#7')
        record = ('public/repo#7', issue_digest(title, body))
        self.assertFalse(issue_may_start('example[bot]', 'owner', [], **kwargs))
        self.assertTrue(issue_may_start('example[bot]', 'owner', [], host_record=record, **kwargs))
        self.assertFalse(issue_may_start('example[bot]', 'owner', [], host_record=('public/repo#8', record[1]), **kwargs))

    @unittest.skipIf(os.environ.get('WHETSTONE_NO_NESTED_SANDBOX'), 'cannot nest sandbox namespaces')
    def test_only_host_input_controls_git_metadata_and_protected_paths(self):
        self.git('symbolic-ref', 'HEAD', 'refs/heads/main')
        (self.repo / 'README.md').write_text('ordinary text')
        (self.repo / 'fixture.dat').write_bytes(bytes((0, 1, 2, 3)))
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests' / '__init__.py').touch()
        (self.repo / 'tests' / 'test_fixture.py').write_text(
            'import unittest\nclass Case(unittest.TestCase):\n def test_fixture(self): self.assertTrue(True)\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'docs: setup')
        base = self.git('rev-parse', 'HEAD')
        remote = self.root / 'public.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.repo), str(remote)], check=True)
        destination = Destination(str(remote), 'refs/heads/main', base)
        with patch.dict(os.environ, {'GIT_DIR': str(self.repo / '.git'), 'GIT_AUTHOR_NAME': 'Fixture Intruder'}):
            for path in ('whetstone/improver/publish.py', 'bench/run.py', 'tests/test_more.py', '.github/workflows/task.yml', 'nested/conftest.py'):
                result = publish(Publication('push', files=((path, 'ordinary text'),), message='docs: update'),
                                 destination=destination, home=self.home, authorize=lambda _: True)
                self.assertEqual(result['status'], 'protected_change_refused')
            denied = publish(Publication('push', files=(('payload.txt', bytes((0, 1))),), message='docs: update'),
                             destination=destination, home=self.home, authorize=lambda _: True)
            self.assertFalse(denied['published'])
            result = publish(Publication('push', files=(('README.md', 'exact public text\r\n'),), message='docs: update'),
                             destination=destination, home=self.home, authorize=lambda _: True)
        self.assertTrue(result['published'], result)
        run = lambda *args: subprocess.check_output(['git', '-C', str(remote), *args])
        self.assertEqual(run('show', 'HEAD:README.md'), b'exact public text\r\n')
        self.assertEqual(run('show', 'HEAD:fixture.dat'), bytes((0, 1, 2, 3)))
        self.assertEqual(run('show', '-s', '--format=%an', 'HEAD').decode().strip(), self.identity['name'])
        self.assertEqual(run('rev-parse', 'HEAD^').decode().strip(), base)

    def test_agent_data_has_no_git_repository_or_host_attachment_interface(self):
        with self.assertRaises(TypeError):
            Publication('push', repo=self.repo, tip='0' * 40, public_base='0' * 40)
        # The data boundary accepts text, not path objects (even if readable).
        path = self.root / 'phrase.txt'
        path.write_text('ordinary host text')
        result = publish(Publication('issue', title='Example', files=(path,)), home=self.home,
                         transport=lambda _: 'created', verify=lambda _: True, authorize=lambda *_: True)
        self.assertFalse(result['published'])
