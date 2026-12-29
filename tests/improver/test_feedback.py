import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


class FeedbackTests(unittest.TestCase):
    def test_ask_hours_come_from_private_policy_and_default_to_disabled(self):
        from whetstone.improver.feedback import FeedbackQuestions

        now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            q = FeedbackQuestions(home)
            params = dict(owner_chat=True, active=False, recent_result_id=22, result_age_seconds=42, cause='scope', consequential=True)
            self.assertIsNone(q.offer(now=now, **params))
            (home / 'feedback-policy.json').write_text('{"active_hours":[4,8]}')
            self.assertIsNone(q.offer(now=now, **params))
            self.assertIsNotNone(q.offer(now=now.replace(hour=6), **params))

    def test_real_feedback_not_quotes_documents_system_or_delegate(self):
        from whetstone.improver.feedback import Detector, groups

        detector = Detector(41, 'codex', 'local')
        detector.user('Please check the test result', 1, 0)
        detector.tool('terminal', error=True)
        detector.assistant(2, 20, final=True)
        correction = detector.user('Não foi isso que eu pedi. Please check the results.', 3, 30)
        self.assertEqual(correction[0].kind, 'correction')
        self.assertEqual(correction[0].cause, 'tool_failure')
        self.assertEqual(correction[0].tools, ('terminal',))
        self.assertTrue(groups(correction)[0]['proposal_eligible'])
        for message in ('> You misunderstood', '```\nI already told you\n```', '[system] You misunderstood', 'Document below:\n\nYou misunderstood', '“You misunderstood” was the example.'):
            with self.subTest(message=message):
                self.assertFalse(detector.user(message, 4, 40))
        for delegated in (Detector(3, 'codex', 'cron'), Detector(4, 'codex', 'local', delegated=True)):
            self.assertFalse(delegated.user('You misunderstood the instruction', 5, 11))

    def test_implicit_signals_remain_hypotheses_and_independence_is_by_session(self):
        from whetstone.improver.feedback import Detector, groups

        signals = []
        for sid in (10, 11):
            detector = Detector(sid, 'codex', 'gui')
            detector.user('Can you summarize the regressions in those three changes?', 1, 0)
            detector.assistant(2, 8, final=True)
            signal = detector.user('Please summarize the regressions from those three changes', 3, 10)[0]
            self.assertEqual(signal.kind, 'rephrased_request')
            self.assertTrue(signal.hypothesis)
            self.assertFalse(groups([signal, signal])[0]['proposal_eligible'])
            signals.append(signal)
        self.assertTrue(groups(signals)[0]['proposal_eligible'])
        self.assertFalse(groups(signals)[0]['may_change_behavior'])

    def test_generated_notices_are_neither_rephrased_requests_nor_feedback_context(self):
        from whetstone.improver.feedback import Detector, spoken_text

        notice = 'Worker finished successfully and is ready to continue.\n\n[ASYNC DELEGATION COMPLETE — synthetic]'
        pasted = 'The agent finished successfully.\n\nSummary: synthetic background output'
        for raw in (notice, pasted):
            self.assertFalse(spoken_text(raw))
        d = Detector(2, 'codex', 'local')
        d.user('Can you explain the result of those tests?', 1, 0)
        d.assistant(2, 5, final=True)
        self.assertFalse(d.user(notice, 3, 8))
        d.assistant(4, 10, final=False, reason='tool_calls')
        self.assertFalse(d.user('Can you explain the result of those tests?', 5, 15))

    def test_exact_replay_and_pasted_background_payload_are_not_rephrasings(self):
        from whetstone.improver.feedback import Detector

        for request, next_request in (
            ('Can you explain the result of those tests?', 'Can you explain the result of those tests?'),
            ('Review the synthetic background test result.', 'Review the background synthetic test result.\n\n' + '  Fixture log entry.\n' * 80),
        ):
            d = Detector(2, 'codex', 'local')
            d.user(request, 1, 0)
            d.assistant(2, 5, final=True)
            self.assertFalse(d.user(next_request, 3, 10))

    def test_question_policy_checks_context_daily_weekly_and_two_ignored(self):
        from whetstone.improver.feedback import FeedbackQuestions

        now = datetime(2026, 1, 2, 10, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'feedback-policy.json').write_text('{"active_hours":[6,18]}')
            questions = FeedbackQuestions(Path(directory))
            params = dict(owner_chat=True, active=False, recent_result_id=22, result_age_seconds=42, cause='tool_failure', consequential=True)
            self.assertIsNone(questions.offer(now=now, **{**params, 'owner_chat':False}))
            self.assertIsNone(questions.offer(now=now, **{**params, 'active':True}))
            self.assertIsNone(questions.offer(now=now.replace(hour=18), **params))
            first = questions.offer(now=now, **params)
            self.assertTrue(first['question'].endswith('?'))
            self.assertIsNone(questions.offer(now=now + timedelta(hours=1), **params))
            second = questions.offer(now=now + timedelta(days=1), **params)
            self.assertIsNotNone(second)
            self.assertIsNone(questions.offer(now=now + timedelta(days=2), **params))
            self.assertIsNone(questions.offer(now=now + timedelta(days=15), **params))
            again = questions.offer(now=now + timedelta(days=16), **params)
            self.assertIsNotNone(again)
            self.assertTrue(questions.answer(again['id'], 'no', message_id=52, owner_chat=True, now=now + timedelta(days=16, minutes=1)))
            self.assertEqual(questions.changes()[0]['effect'], 'pending')
            self.assertTrue(questions.record_effect(again['id'], 'no_change'))
            self.assertEqual(questions.changes()[0]['effect'], 'no_change')
            questions.set_enabled(False)
            self.assertIsNone(questions.offer(now=now + timedelta(days=18), **params))

    def test_weekly_limit_and_quiet_hours(self):
        from whetstone.improver.feedback import FeedbackQuestions

        now = datetime(2026, 1, 1, 6, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'feedback-policy.json').write_text('{"active_hours":[6,18]}')
            q = FeedbackQuestions(Path(directory))
            params = dict(owner_chat=True, active=False, recent_result_id=22, result_age_seconds=42, cause='scope', consequential=True)
            self.assertIsNone(q.offer(now=now.replace(hour=5, minute=59), **params))
            for i in range(3):
                when = now + timedelta(days=i)
                item = q.offer(now=when, **params)
                self.assertTrue(q.answer(item['id'], 'yes', message_id=10+i, owner_chat=True, now=when + timedelta(minutes=1)))
            self.assertIsNone(q.offer(now=now + timedelta(days=3), **params))
            self.assertIsNotNone(q.offer(now=now + timedelta(days=7), **params))
