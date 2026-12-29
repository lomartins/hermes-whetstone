import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from whetstone.improver.publish import Destination, Publication, publish, verify_commit


class PublishTests(unittest.TestCase):
    def test_issue_attachment_comes_from_frozen_change_data(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / 'denylist.txt').write_text('Synthetic Private Name\n')
        dest = Destination('https://example.com/project')
        files = [['attachment.txt', 'ordinary text']]
        request = Publication('issue', title='Documentation', body='Example attachments', files=files)

        def authorize(payload):
            files[0][1] = 'Synthetic Private Name'
            return payload.destination == dest

        def send(payload):
            return payload.files

        expected = (('attachment.txt', b'ordinary text'),)
        result = publish(request, destination=dest, home=home, authorize=authorize,
                         transport=send, verify=lambda payload, sent: payload.files == sent == expected)
        self.assertTrue(result['published'], result)

    @unittest.skipIf(os.environ.get('WHETSTONE_NO_NESTED_SANDBOX'), 'cannot nest sandbox namespaces')
    def test_host_tests_run_at_exact_tip_not_the_worktree(self):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args]).decode().strip()

        git('init', '-q')
        git('config', 'user.name', 'Synthetic Author')
        git('config', 'user.email', 'public' + '@' + 'example.invalid')
        git('config', 'commit.gpgsign', 'false')
        rel = repo / 'tests' / 'test_fixture.py'
        rel.parent.mkdir()
        (rel.parent / '__init__.py').touch()
        (repo / 'fixture_marker.py').write_text('EXPECTED = True\n')
        good = ('import os, subprocess, sys, unittest\n'
                'class Test(unittest.TestCase):\n'
                '    def test_pass(self):\n'
                '        self.assertEqual(os.environ.get("WHETSTONE_NO_NESTED_SANDBOX"), "1")\n'
                '        subprocess.run([sys.executable, "-c", "import fixture_marker"], check=True)\n'
                '        self.assertTrue(True)\n')
        rel.write_text(good)
        git('add', '.')
        git('commit', '-qm', 'test: passing fixture')
        verified = git('rev-parse', 'HEAD')
        rel.write_text(good.replace('assertTrue(True)', 'assertTrue(False)'))
        git('commit', '-qam', 'test: failing fixture')
        broken = git('rev-parse', 'HEAD')
        rel.write_text(good)
        self.assertTrue(verify_commit(repo, verified))
        self.assertFalse(verify_commit(repo, broken))
