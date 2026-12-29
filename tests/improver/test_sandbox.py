import shutil
import os
import sys
import tempfile
import unittest
from pathlib import Path


class SandboxTests(unittest.TestCase):
    @unittest.skipIf(os.environ.get('WHETSTONE_NO_NESTED_SANDBOX'), 'cannot nest sandbox namespaces')
    def test_only_synthetic_own_login_visible_real_bwrap(self):
        from whetstone.improver.executors import LOGIN, SANDBOX_HOME, capture, sandbox_argv

        if not shutil.which('bwrap'):
            self.skipTest('bubblewrap not installed')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / 'private-canary'
            own = root / 'fixture-oauth'
            clean = root / 'clean'
            clean.mkdir()
            private.write_text('canary must not be readable')
            own.write_text('synthetic own CLI login')
            (clean / 'README.md').write_text('synthetic checkout')
            py = Path(sys.executable).resolve()
            if not py.is_relative_to('/usr'):
                py = Path('/usr/bin/python3')
            script = ('import os,sys,pathlib; p=pathlib.Path; '
                      'assert not p(sys.argv[1]).exists(); '
                      'assert not (p(os.environ["HOME"]) / ".ssh").exists(); '
                      'assert "GH_TOKEN" not in os.environ; '
                      'assert p("/checkout/README.md").exists(); '
                      'assert p(sys.argv[2]).read_text()=="synthetic own CLI login"; print("isolated")')
            self.assertEqual(Path(LOGIN['codex'][1]).parent.parent, Path(SANDBOX_HOME))
            argv = sandbox_argv([str(py), '-c', script, str(private), LOGIN['codex'][1]], checkout=clean,
                                login=(own, LOGIN['codex'][1]))
            result = capture(argv, timeout=8, env={'PATH': '/usr/bin', 'GH_' + 'TOKEN': 'fixture'})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'isolated')
