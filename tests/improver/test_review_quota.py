import unittest
import tempfile
import json

from pathlib import Path

from unittest.mock import patch

from whetstone.improver.executors import Capture, _invocation

from whetstone.improver.quota import read_quota

def event(now, **info):
    info.setdefault('unifiedWindows', {name: {'utilization': used, 'resetsAt': now + 20000}
                    for name, used in [('five_hour', .1), ('seven_day', .72)]})
    return json.dumps({'type': 'rate_limit_event', 'rate_limit_info': info})


class QuotaTests(unittest.TestCase):
    def temp_path(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_pause_does_not_record_an_unattempted_claude_probe(self):
        tmp_path = self.temp_path()
        from unittest.mock import patch
        (tmp_path / 'PAUSE').touch()
        with patch('whetstone.improver.quota.capture') as capture:
            read_quota(hermes=tmp_path, home=tmp_path, providers={'claude'})
        capture.assert_not_called()
        assert not (tmp_path / 'claude-quota.json').exists()

    def test_lean_argv_is_shared_and_outside_sandbox(self):
        tmp_path = self.temp_path()
        now = 100000
        with patch('whetstone.improver.quota.time.time', return_value=now), patch('whetstone.improver.quota.capture', side_effect=[
            Capture(event(now), '', 0, 0), Capture('fixture\tweekly\t53%\t', '', 0, 0),
        ]) as capture:
            q = read_quota(hermes=tmp_path, home=tmp_path, providers={'claude', 'agy'})
        assert round(q['claude']['remaining_percent']) == 28
        assert q['agy']['remaining_percent'] == 53
        claude, agy = [c.args[0] for c in capture.call_args_list]
        assert [Path(claude[0]).name, *claude[1:]] == [
            'claude', '-p', 'Reply only OK', '--model', 'haiku', '--output-format', 'stream-json', '--verbose',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--disable-slash-commands',
            '--setting-sources', '', '--tools', '', '--no-session-persistence']
        assert [Path(agy[0]).name, *agy[1:]] == ['agy', 'usage']
        run, stdin, _ = _invocation('claude', 'sample text', 'haiku')
        assert run[2:4] == claude[3:5]
        assert '--mcp-config' in run and '--verbose' in run
        assert b'sample text' in stdin

    def test_claude_cache_blocks_duplicate_unknown_probes(self):
        tmp_path = self.temp_path()
        def read(now):
            with patch('whetstone.improver.quota.time.time', return_value=now):
                return read_quota(hermes=tmp_path, home=tmp_path, providers={'claude'})['claude']
        with patch('whetstone.improver.quota.capture', side_effect=[Capture(event(100000), '', 0, 0), Capture('{}', '', 0, 0)]) as run:
            assert read(100000)['level'] == 'essential'
            assert read(103599)['level'] == 'essential'
            assert run.call_count == 1
            assert read(103601)['level'] == 'unknown'
            assert read(200000)['level'] == 'unknown'
            assert run.call_count == 2

    def test_claude_overage_is_off_even_when_windows_are_unknown(self):
        tmp_path = self.temp_path()
        with patch('whetstone.improver.quota.capture', return_value=Capture(event(100000, overageStatus='allowed', unifiedWindows={}), '', 0, 0)), \
             patch('whetstone.improver.quota.time.time', return_value=100000):
            q = read_quota(hermes=tmp_path, home=tmp_path, providers={'claude'})
        assert q['claude']['level'] == 'off'
        assert q['claude']['billing_blocked']
