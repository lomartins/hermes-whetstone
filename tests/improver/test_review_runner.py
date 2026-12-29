import unittest
import tempfile
import os
import socket
import subprocess
import time
from dataclasses import replace

import sys

from pathlib import Path

from unittest.mock import patch

from whetstone.improver.cycle import Action, ActionRunner

from whetstone.improver.executors import _clean_checkout, capture, sandbox_argv

def action(state, restore=None, key='config'):
    return Action(key, 'Local fixture', 'Improve example', 'rating', 2 if key == 'config' else 0, 'Restore',
                  snapshot=lambda: state['value'], apply=lambda: state.update(value=1), healthy=lambda: state['ok'],
                  measure=lambda: state['value'], restore=restore or (lambda value: state.update(value=value)),
                  window_seconds=60)


class RunnerTests(unittest.TestCase):
    def temp_path(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_staged_target_change_refuses_apply_and_does_not_undo_it(self):
        state = {'value': 0, 'ok': True}
        work = action(state, key='benchmark_run')
        runner = ActionRunner(self.temp_path(), {work.key: work})
        staged = runner.stage(work.key)
        state['value'] = 9
        self.assertEqual(runner.start(work.key, [1], now=100, staged=staged)['status'], 'stale_stage')
        self.assertEqual(state['value'], 9)

    def test_undo_is_recorded_and_conflict_safe_even_when_paused(self):
        home = self.temp_path()
        state = {'value': 0, 'ok': True}
        work = action(state, key='benchmark_run')
        registry = {work.key: work}
        result = ActionRunner(home, registry).start(work.key, [1], now=100)
        self.assertEqual(result['undo'], 'whetstone undo 1')
        runner = ActionRunner(home, registry)
        self.assertEqual(runner.ledger.get(1)['measured_result']['undo'], result['undo'])
        (home / 'PAUSE').touch()
        state['value'] = 9
        self.assertEqual(runner.undo(1, now=102)['status'], 'rollback_conflict')
        self.assertEqual(state['value'], 9)
        state['value'] = 1
        self.assertEqual(runner.undo(1, now=103)['status'], 'undone')
        self.assertEqual(state['value'], 0)
        self.assertEqual(runner.undo(1, now=104)['status'], 'undo_unavailable')

    def test_incomplete_evaluation_reverts_even_when_metric_rises(self):
        state = {'value': 0, 'ok': True}
        work = replace(action(state, key='benchmark_run'), evaluation_complete=lambda: False)
        runner = ActionRunner(self.temp_path(), {work.key: work})
        self.assertEqual(runner.start(work.key, [1], now=100)['status'], 'reverted')
        self.assertEqual(state['value'], 0)

    def test_cli_undo_reopens_private_adapter_in_new_process(self):
        home = self.temp_path()
        adapter = home / 'actions.py'
        adapter.write_text("""target = HOME / 'example.txt'
def restore(value): target.write_text(value)
def snapshot(): return target.read_text()
work = Action('benchmark_run', 'Example', 'Improve example', 'count', 0, 'Restore', snapshot,
              lambda: restore('1'), lambda: True, lambda: int(snapshot()), restore)
ACTIONS = {work.key: work}
""")
        adapter.chmod(0o600)
        target = home / 'example.txt'
        target.write_text('0')
        from whetstone.improver.cycle import _installed_actions
        result = ActionRunner(home, _installed_actions(home)).start('benchmark_run', [1], now=time.time())
        self.assertEqual(result['status'], 'improved')
        run = subprocess.run([sys.executable, '-B', '-m', 'whetstone', 'undo', str(result['proposal_id'])],
                             env={**os.environ, 'WHETSTONE_HOME': str(home)}, capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(target.read_text(), '0')

    def test_pause_does_not_block_rollback(self):
        tmp_path = self.temp_path()
        from whetstone.improver.cycle import run_cycle

        state = {'value': 0, 'ok': True}
        work = action(state)
        assert ActionRunner(tmp_path, {work.key: work}).start(work.key, [1], now=100)['status'] == 'measuring'
        state.update(ok=False)
        (tmp_path / 'PAUSE').touch()
        result = run_cycle(home=tmp_path, registry={work.key: work})
        assert result['status'] == 'reverted'
        assert state['value'] == 0

    def test_failed_rollback_does_not_overwrite_owner_repair(self):
        tmp_path = self.temp_path()
        state = {'value': 0, 'ok': True, 'fail': True}
        def restore(value):
            if state['fail']:
                raise RuntimeError('synthetic failure')
            state['value'] = value
        work = action(state, restore)
        runner = ActionRunner(tmp_path, {work.key: work})
        assert runner.start(work.key, [1], now=100)['status'] == 'measuring'
        state.update(ok=False)
        assert runner.resume(now=170)['status'] == 'rollback_failed'
        state.update(value=3, fail=False)
        assert runner.resume(now=171)['status'] == 'rollback_conflict'
        assert state['value'] == 3

    def test_success_does_not_create_standalone_undo_backup_files(self):
        tmp_path = self.temp_path()
        state = {'value': 0, 'ok': True}
        work = action(state)
        runner = ActionRunner(tmp_path, {work.key: work})
        assert runner.start(work.key, [1], now=100)['status'] == 'measuring'
        assert runner.resume(now=170)['status'] == 'improved'
        assert not list(tmp_path.glob('undo-*.json'))

    def test_opaque_repo_mutation_is_refused(self):
        tmp_path = self.temp_path()
        state = {'value': 0, 'ok': True}
        work = action(state, key='repo_change')
        runner = ActionRunner(tmp_path, {work.key: work})
        result = runner.start(work.key, [1], now=100)
        assert result['status'] == 'tier3_refused'
        assert state['value'] == 0
        assert any(event['kind'] == 'tier3_question' for event in runner.ledger.load()['events'])

    def test_checkout_includes_export_ignored_committed_files(self):
        tmp_path = self.temp_path()
        import subprocess
        import time
        repo = tmp_path / 'repo'
        repo.mkdir()
        def git(*args, data=None):
            return subprocess.run(['git', '-C', str(repo), *args], input=data, check=True, capture_output=True).stdout.strip()
        git('init', '-q')
        (repo / '.gitattributes').write_text('.gitattributes export-ignore\nhidden.txt export-ignore\n')
        (repo / 'hidden.txt').write_bytes(b'sample' + bytes((255,)))
        git('add', '.')
        tree = git('write-tree')
        stamp = str(17 * 10**8).encode()
        person = b'A <' + b'a' + bytes((64,)) + b'example.invalid> ' + stamp + b' +0000\n'
        tip = git('hash-object', '-w', '-t', 'commit', '--stdin', data=b'tree ' + tree + b'\nauthor ' + person + b'committer ' + person + b'\nFixture\n')
        git('update-ref', 'HEAD', tip.decode())
        folder = tmp_path / 'checkout'
        _clean_checkout(repo, folder, time.monotonic() + 5)
        assert (folder / 'hidden.txt').read_bytes() == b'sample' + bytes((255,))
        assert (folder / '.gitattributes').exists()

    @unittest.skipIf(os.environ.get('WHETSTONE_NO_NESTED_SANDBOX'), 'cannot nest sandbox namespaces')
    def test_sandbox_cannot_reach_host_loopback_or_abstract_socket(self):
        tmp_path = self.temp_path()
        import os
        loopback = '.'.join(map(str, (127, 0, 0, 1)))
        with socket.socket() as server, socket.socket(socket.AF_UNIX) as unix:
            server.bind((loopback, 0))
            server.listen()
            address = '\0engram-canary-' + str(os.getpid())
            unix.bind(address)
            unix.listen()
            with socket.create_connection(server.getsockname(), timeout=1):
                with server.accept()[0]:
                    pass
            py = Path('/usr/bin/python3')
            script = '''import socket, sys
assert socket.gethostname() == 'whetstone-worker'
for kind, address in [(socket.AF_INET, (sys.argv[1], int(sys.argv[2]))), (socket.AF_UNIX, chr(0) + sys.argv[3])]:
    with socket.socket(kind) as sock:
        sock.settimeout(1)
        try:
            sock.connect(address)
        except OSError:
            continue
        raise AssertionError('host canary reachable')
print('isolated')
'''
            argv = sandbox_argv([str(py), '-c', script, loopback, str(server.getsockname()[1]), address[1:]], checkout=tmp_path)
            result = capture(argv, timeout=8)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == 'isolated'

    def test_expiring_login_is_never_mounted(self):
        tmp_path = self.temp_path()
        import json
        import time
        from whetstone.improver.executors import LOGIN, execute

        source = tmp_path / LOGIN['claude'][0]
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps({'claudeAiOauth': {'expiresAt': int(time.time() * 1000) + 5000}}))
        data = tmp_path / 'private'
        with patch.object(Path, 'home', return_value=tmp_path), patch('whetstone.improver.executors.sandbox_argv', return_value=['true']) as sandbox:
            result = execute('claude', 'fixture', home=data)
        assert result.error_class == 'login_refresh_required'
        sandbox.assert_not_called()

    @unittest.skipIf(os.environ.get('WHETSTONE_NO_NESTED_SANDBOX'), 'cannot nest sandbox namespaces')
    def test_https_relay_denies_private_dns_result_from_inside_sandbox(self):
        tmp_path = self.temp_path()
        import time
        from whetstone.improver._network import relay

        address = '.'.join(map(str, (127, 0, 0, 1)))
        with socket.socket() as canary:
            canary.bind((address, 0))
            canary.listen()
            def resolve(*args):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]
            script = '''import os, socket
from urllib.parse import urlsplit
proxy = urlsplit(os.environ['HTTPS_PROXY'])
with socket.create_connection((proxy.hostname, proxy.port), timeout=3) as conn:
    conn.sendall(b'CONNECT fixture.invalid:443 HTTP/1.1\\r\\n\\r\\n')
    assert b'403' in conn.recv(512)
print('blocked')
'''
            with relay(tmp_path, deadline=time.monotonic() + 6, hosts={'fixture.invalid'}, resolver=resolve) as path:
                result = capture(sandbox_argv(['/usr/bin/python3', '-c', script], checkout=tmp_path, proxy=path), timeout=5)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == 'blocked'
            canary.settimeout(.1)
            with self.assertRaises(TimeoutError):
                canary.accept()
