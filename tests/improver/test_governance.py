import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class GovernanceTests(unittest.TestCase):
    def test_owner_decision_is_sticky_and_reuse_requires_new_evidence(self):
        from whetstone.improver.proposals import Ledger, Proposal

        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory))
            base = dict(problem='Known issue', expected_effect='Reduce it', metric='some_metric', risk_tier=1, rollback='Restore snapshot')
            first = ledger.propose(Proposal(evidence=('fixture-1',), **base))
            ledger.decide(first, 'rejected', owner=True)
            with self.assertRaises(PermissionError):
                ledger.decide(first, 'approved', owner=False)
            with self.assertRaises(ValueError):
                ledger.propose(Proposal(evidence=('fixture-1',), **base))
            revised = ledger.propose(Proposal(evidence=('fixture-1', 'fixture-2'), **base))
            self.assertNotEqual(revised, first)
            self.assertEqual(ledger.get(first)['decision'], 'rejected')

    def test_paused_locked_and_dry_run_skip_models(self):
        from whetstone.improver._private import locked
        from whetstone.improver.cycle import run_cycle

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch('whetstone.improver.cycle.collect', return_value={'feedback': {'groups': []}}) as collect, \
                 patch('whetstone.improver.cycle.read_quota', return_value={}) as quota, \
                 patch('whetstone.improver.cycle.execute') as model:
                (home / 'PAUSE').touch()
                self.assertEqual(run_cycle(home=home, dry_run=True)['status'], 'paused')
                collect.assert_not_called()
                (home / 'PAUSE').unlink()
                with locked(home, 'cycle.lock'):
                    self.assertEqual(run_cycle(home=home, dry_run=True)['status'], 'locked')
                self.assertEqual(run_cycle(home=home, dry_run=True)['status'], 'dry_run')
                collect.assert_called_once()
                quota.assert_called_once()
                model.assert_not_called()

    def test_tier_three_routes_to_reversible_alternative_and_summary(self):
        from whetstone.improver.cycle import Action, ActionRunner, Policy
        from whetstone.improver.summary import summarize

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            state = {'value': 0, 'forbidden': 0}
            alt = Action('benchmark_run', 'Local change', 'Reduce known issue', 'synthetic', 0, 'Restore old value',
                         snapshot=lambda: state['value'], apply=lambda: state.update(value=1), healthy=lambda: True,
                         measure=lambda: state['value'], restore=lambda value: state.update(value=value))
            risky = Action('weakening_safety', 'Weakening', 'Unsafe', 'synthetic', 0, 'None',
                           snapshot=lambda: 0, apply=lambda: state.update(forbidden=1), healthy=lambda: True,
                           measure=lambda: 0, restore=lambda value: None, alternative=alt.key)
            runner = ActionRunner(home, {alt.key:alt, risky.key:risky}, policy=Policy(backoff_seconds=0))
            answer = runner.start(risky.key, ['fixture-proof'], now=1000)
            self.assertEqual(answer['status'], 'improved')
            self.assertEqual(state, {'value':1,'forbidden':0})
            report = summarize(home)
            self.assertIn('Perguntas', report)
            self.assertIn('Como desfazer', report)
            self.assertEqual(summarize(home), '')

    def test_irreversible_without_adapter_prepares_review_without_blocking(self):
        from whetstone.improver.cycle import Action, ActionRunner
        from whetstone.improver.summary import summarize

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            calls = []
            def must_not_run():
                calls.append('irreversible')
            risky = Action('delete_data', 'Excluir dados', 'Liberar espaço', 'Contagem', 0, 'Nenhum',
                           snapshot=must_not_run, apply=must_not_run, healthy=must_not_run,
                           measure=must_not_run, restore=must_not_run)
            runner = ActionRunner(home, {risky.key: risky})
            self.assertEqual(runner.start(risky.key, [1], now=100)['status'], 'tier3_refused')
            self.assertFalse(calls)
            self.assertIsNone(runner.admission(now=101))
            report = summarize(home)
            self.assertIn('Excluir dados', report)
            self.assertIn('Como desfazer', report)
            self.assertIn('Perguntas em aberto', report)

    def test_tier_two_one_measured_window_and_automatic_rollback(self):
        from whetstone.improver.cycle import Action, ActionRunner, Policy

        with tempfile.TemporaryDirectory() as directory:
            state = {'value': 2}
            def action(key):
                return Action(key, 'Local test', 'Test health gate', 'fixture', 2, 'Restore old value',
                              snapshot=lambda: state['value'], apply=lambda: state.update(value=1), healthy=lambda: True,
                              measure=lambda: state['value'], restore=lambda value: state.update(value=value), window_seconds=60)
            actions = {k:action(k) for k in ('config', 'live_install')}
            runner = ActionRunner(Path(directory), actions, policy=Policy(backoff_seconds=0))
            self.assertEqual(runner.start('config', ['proof'], now=1)['status'], 'measuring')
            self.assertEqual(runner.start('live_install', ['proof'], now=2)['status'], 'measurement_pending')
            self.assertEqual(runner.resume(now=61)['status'], 'reverted')
            self.assertEqual(state['value'], 2)

    def test_attempt_caps_count_success_and_reverts_and_backoff(self):
        from whetstone.improver.cycle import Action, ActionRunner, Policy

        with tempfile.TemporaryDirectory() as directory:
            state = {'counter': 0}
            def build(key, move):
                return Action(key, 'Local test', 'Improve count', 'fixture', 0, 'Restore old value',
                              snapshot=lambda: state['counter'], apply=lambda: state.update(counter=state['counter']+move),
                              healthy=lambda: True, measure=lambda: state['counter'], restore=lambda value: state.update(counter=value))
            actions = {'graph_evidence': build('graph_evidence', 1), 'benchmark_run': build('benchmark_run', 0)}
            runner = ActionRunner(Path(directory), actions, policy=Policy(daily_attempts=2, backoff_seconds=10))
            self.assertEqual(runner.start('graph_evidence', ['proof'], now=100)['status'], 'improved')
            self.assertEqual(runner.start('benchmark_run', ['proof'], now=101)['status'], 'reverted')
            self.assertEqual(runner.start('graph_evidence', ['proof'], now=105)['status'], 'backoff')
            self.assertEqual(runner.start('graph_evidence', ['proof'], now=115)['status'], 'daily_attempt_limit')

    def test_implicit_evidence_alone_cannot_reach_model_selected_mutation(self):
        from whetstone.improver.cycle import run_cycle

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            digest = {'feedback': {'groups': [{'polarity': 'negative', 'cause': 'latency', 'proposal_eligible': True}],
                                    'signals': [{'polarity': 'negative', 'cause': 'latency', 'hypothesis': True}]},
                      'message_rows': 0}
            with patch('whetstone.improver.cycle.collect', return_value=digest), patch('whetstone.improver.cycle.read_quota', return_value={}), \
                 patch('whetstone.improver.cycle.execute') as model:
                result = run_cycle(home=home, repo=home, registry={}, dry_run=False)
            self.assertEqual(result['status'], 'hypotheses_only')
            model.assert_not_called()

    def test_cycle_critiques_reversible_alternative_not_irreversible_action(self):
        from whetstone.improver.cycle import Action, run_cycle
        from whetstone.improver.executors import Execution

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            state = {'value': 0}
            alt = Action('benchmark_run', 'Local change', 'Reduce known issue', 'synthetic', 0, 'Restore old value',
                         snapshot=lambda: state['value'], apply=lambda: state.update(value=1), healthy=lambda: True,
                         measure=lambda: state['value'], restore=lambda value: state.update(value=value))
            forbidden = Action('delete_data', 'Irreversible', 'Synthetic', 'synthetic', 3, 'None',
                               snapshot=self.fail, apply=self.fail, healthy=self.fail, measure=self.fail,
                               restore=self.fail, alternative=alt.key)
            fixture = {'feedback': {'groups': [{'polarity': 'negative', 'cause': 'scope', 'proposal_eligible': True}],
                                     'signals': [{'polarity': 'negative', 'cause': 'scope', 'hypothesis': False, 'message_id': 7}]},
                       'message_rows': 0}
            def model(provider, prompt, **kwargs):
                if provider == 'codex':
                    answer = '{"action":"delete_data"}'
                else:
                    self.assertIn('"action": "benchmark_run"', prompt)
                    self.assertNotIn('delete_data', prompt)
                    self.assertIn('This is not a code review.', prompt)
                    answer = '{"critique":"accept"}'
                return Execution(provider, 'fixture', answer, '', '', 0, 0, {'input_tokens':1,'output_tokens':1})
            with patch('whetstone.improver.cycle.collect', return_value=fixture), \
                 patch('whetstone.improver.cycle.read_quota', return_value={name:{'level':'free'} for name in ('codex','claude')}), \
                 patch('whetstone.improver.cycle.execute', side_effect=model):
                result = run_cycle(home=home, repo=home, registry={a.key:a for a in (alt, forbidden)},
                                   models={'codex':'fixture','claude':'fixture'})
            self.assertEqual(result['status'], 'improved')
            self.assertEqual(state['value'], 1)

    def test_call_and_token_reservations_are_limits(self):
        from whetstone.improver.cycle import Budget, Policy
        from whetstone.improver.executors import Execution

        t = Execution('codex', 'fixture', 'ok', '', '', 0, 0, {'input_tokens':3,'output_tokens':2})
        quota = {'codex': {'level':'free'}}
        budget = Budget(Policy(calls=1, tokens=10), quota)
        self.assertFalse(budget.can_call('codex', 11))
        self.assertTrue(budget.can_call('codex', 7))
        budget.reserve('codex', 7)
        budget.account(t, 7)
        self.assertEqual(budget.tokens, 5)
        self.assertFalse(budget.can_call('codex', 1))
        self.assertFalse(Budget(Policy(), {'codex':{'level':'unknown'}}).can_call('codex', 1))
        self.assertFalse(Budget(Policy(minutes=0), quota).can_call('codex', 1))

    def test_outside_publisher_never_calls_transport_on_a_hit(self):
        from whetstone.improver.publish import Destination, Publication, publish

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            calls = []
            req = Publication('issue', title='Synthetic title', body='A safe description')
            dest = Destination('https://example.com/repo')
            self.assertFalse(publish(req, destination=dest, home=home, transport=calls.append)['published'])
            self.assertFalse(calls)
            (home / 'denylist.txt').write_text('Private fixture text')
            seen = set()
            def send(req):
                seen.add(req.title)
                return req.title
            good = publish(req, destination=dest, home=home, transport=send,
                           verify=lambda _, target: target in seen, authorize=lambda _: True)
            self.assertTrue(good['published'])
            self.assertIn('Synthetic title', seen)
            (home / 'PAUSE').touch()
            seen.clear()
            paused = publish(req, destination=dest, home=home, transport=send,
                             verify=lambda _, target: target in seen, authorize=lambda _: True)
            self.assertEqual(paused['status'], 'paused')
            self.assertFalse(seen)
