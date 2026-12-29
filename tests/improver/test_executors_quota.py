import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ExecutorTests(unittest.TestCase):
    def test_zero_exit_with_empty_output_is_failure_for_every_cli(self):
        from whetstone.improver.executors import execute, LOGIN, VENDORS

        for vendor in VENDORS:
            with self.subTest(vendor=vendor), tempfile.TemporaryDirectory() as home:
                script = Path(home) / 'fixture.py'
                script.write_text('import sys; print("no output produced: tool auto-denied", file=sys.stderr)')
                login = Path(home) / LOGIN[vendor][0]
                login.parent.mkdir(parents=True)
                login.write_text('{}')
                with patch('whetstone.improver.executors._invocation', return_value=([sys.executable, str(script)], b'', None)), \
                     patch.object(Path, 'home', return_value=Path(home)), \
                     patch('whetstone.improver.executors._login_ready', return_value=True), \
                     patch('whetstone.improver.executors._binary'), \
                     patch('whetstone.improver.executors.sandbox_argv', side_effect=lambda argv, **kw: argv):
                    result = execute(vendor, 'test', model='opencode-go/example' if vendor == 'opencode' else None, home=Path(home))
                self.assertEqual(result.returncode, 0)
                self.assertFalse(result.ok)
                self.assertIn(result.error_class, {'tool_denied', 'empty_output'})

    def test_argv_and_group_timeout_and_output_cap(self):
        from whetstone.improver.executors import capture

        echoed = capture([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())'], stdin=b'$(do not run)')
        self.assertEqual(echoed.stdout, '$(do not run)')
        code = 'import subprocess,sys; subprocess.Popen([sys.executable,"-c","import time;time.sleep(15)"]); print("child",flush=True)'
        result = capture([sys.executable, '-c', code], timeout=.3)
        self.assertEqual(result.error_class, 'timeout')
        self.assertLess(result.duration_seconds, 3)
        huge = capture([sys.executable, '-c', 'print("x" * 32768)'], max_output=1024)
        self.assertEqual(huge.error_class, 'output_limit')
        self.assertLessEqual(len(huge.stdout.encode()), 1024)
        with self.assertRaises(TypeError):
            capture('echo hello')

    def test_agy_prompt_stdin_actual_model_and_usage(self):
        from whetstone.improver.executors import _invocation, interpret, Capture

        argv, prompt, _ = _invocation('agy', 'The example document', 'fixture')
        self.assertIn('--sandbox', argv)
        self.assertIn('plan', argv)
        self.assertNotIn('--dangerously-skip-permissions', argv)
        self.assertNotIn('The example document', ' '.join(argv))
        payload = json.loads(prompt)
        self.assertEqual(payload['event'], 'user')
        self.assertIn('Do not use tools', payload['message']['content'])
        self.assertIn('The example document', payload['message']['content'])
        event = {'event':'result','result':{'status':'SUCCESS','response':'ok','usage':{'input_tokens':20},'conversation_id':'test-session'}}
        result = interpret('agy', Capture(json.dumps(event), '', 0, 1.0))
        self.assertEqual(result.model, 'unverified')
        self.assertEqual(result.text, 'ok')
        self.assertEqual(result.usage, {'input_tokens':20})
        self.assertEqual(result.conversation_id, 'test-session')

    def test_no_structured_answer_is_not_success(self):
        from whetstone.improver.executors import interpret, Capture

        self.assertFalse(interpret('codex', Capture('{"type":"thread.started"}', '', 0, 1.)).ok)
        result = interpret('claude', Capture('{"type":"result","result":"some answer","modelUsage":{"actual-model":{}}}', '', 0, 1.))
        self.assertTrue(result.ok)
        self.assertEqual(result.model, 'actual-model')


class QuotaTests(unittest.TestCase):
    def test_filters_stale_unknown_and_uses_most_constrained_window(self):
        from whetstone.improver.quota import normalize, permits

        cached = {'age_s': 5, 'providers': {'openai-codex': {'windows': [{'label':'Weekly','used_percent':51}, {'label':'5h','used_percent':5}]}, 'opencode-go': {'windows': [{'label':'Monthly','used_percent':81}]}}}
        claude = {'fixture': {'at': 1, 'payload': {'five_hour': {'utilization':0}, 'seven_day': {'utilization':0}}}}
        data = normalize(cached, 'Gemini Models\tWeekly\t55%\t\nClaude and GPT models\tWeekly\t100%\t', claude, now=10001)
        self.assertEqual(data['claude']['level'], 'unknown')
        self.assertEqual(data['codex']['remaining_percent'], 49)
        self.assertEqual(data['opencode']['level'], 'off')
        self.assertEqual(data['agy']['remaining_percent'], 55)
        self.assertFalse(permits(data['codex'], optional=True))
        self.assertTrue(permits(data['codex'], optional=False))
        self.assertFalse(permits(data['claude'], optional=False))

    def test_cached_sources_are_read_directly_and_agy_is_not_sandboxed(self):
        import json
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import patch
        from whetstone.improver.executors import Capture
        from whetstone.improver.quota import read_quota

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'quota_cache.json').write_text(json.dumps({'fetched_at': time.time() - 1,
                'providers': {'openai-codex': {'windows': [{'used_percent': 21}]}}}))
            with patch('whetstone.improver.quota.capture', return_value=Capture('Gemini Models\tWeekly\t60%\t\n', '', 0, 0)) as capture:
                quota = read_quota(hermes=root, home=root, providers={'agy'})
            self.assertEqual(quota['codex']['remaining_percent'], 79)
            self.assertEqual(quota['agy']['remaining_percent'], 60)
            self.assertEqual(capture.call_args.args[0], ['agy', 'usage'])

    def test_metered_credit_and_overage_modes_disable_background_work(self):
        from whetstone.improver.quota import normalize, permits

        data = normalize({'age_s': 2, 'providers': {
            'openai-codex': {'billing_mode': 'pay-as-you-go', 'windows': [{'used_percent': 0}]},
            'opencode-go': {'account_balances': [{'remaining': 50}], 'windows': [{'used_percent': 0}]},
        }}, 'Gemini Models\tWeekly\t99%\t', {'at': 995, 'payload': {
            'five_hour': {'utilization': 1}, 'seven_day': {'utilization': 1}, 'extra_usage': {'is_enabled': True},
        }}, now=1000)
        for provider in ('claude', 'codex', 'opencode'):
            self.assertEqual(data[provider]['level'], 'off')
            self.assertFalse(permits(data[provider], optional=False))
        self.assertTrue(permits(data['agy'], optional=False))

    def test_missing_or_invalid_window_and_cached_expiry_fail_closed(self):
        from whetstone.improver.quota import normalize

        cached = {'age_s': 1, 'providers': {'openai-codex': {'windows':[{'used_percent':0}, {'used_percent':None}]}, 'opencode-go': {'windows':[{'used_percent':0, 'reset_at':'1970-01-01T00:00:00Z'}]}}}
        data = normalize(cached, 'Test\tweekly\t101%\t', {}, now=1000)
        self.assertTrue(all(q['level'] == 'unknown' for q in data.values()))
        for remaining, level in ((51, 'free'), (50, 'essential'), (20, 'essential'), (19, 'off')):
            self.assertEqual(normalize({}, f'Test\tweekly\t{remaining}%\t', {}, now=1000)['agy']['level'], level)
