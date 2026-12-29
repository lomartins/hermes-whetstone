"""Collect, diagnose, seek independent critique, and run registered reversible work."""

import argparse
import hashlib
import json
import math
import os
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from ._private import atomic_json, data_home, hermes_home, locked, read_json
from .collect import LATENCY_NOTE, collect
from .executors import VENDORS, execute
from .feedback import MODELS, model_family
from .proposals import Ledger, Proposal
from .quota import permits, read_quota

# Only installed/trusted adapters enter this registry. A model can select a key;
# it can never define an operation, permissions, path, tier, threshold or argv.
TIERS = {
    'benchmark_run': 0, 'graph_evidence': 0, 'digest': 0,
    'skill_patch': 1, 'skill_create': 1, 'skill_archive': 1, 'agent_create': 1, 'schedule_create': 1,
    'config': 2, 'model_change': 2, 'prompt_change': 2, 'core_memory': 2, 'live_install': 2,
    # Arbitrary callbacks cannot prove that security controls only tighten.
    'repo_change': 3, 'tightening_safety': 3,
    'weakening_safety': 3, 'delete_data': 3, 'spend_money': 3, 'message_people': 3,
    'credentials': 3, 'visibility': 3,
}


@dataclass(frozen=True)
class Policy:
    calls: int = 2
    tokens: int = 24000
    minutes: float = 2
    open_prs: int = 1
    daily_attempts: int = 3
    backoff_seconds: int = 900
    reserve_tokens: int = 12000
    min_tier2_window: int = 60

    def __post_init__(self):
        for name in ('calls', 'tokens', 'open_prs', 'daily_attempts', 'backoff_seconds', 'reserve_tokens', 'min_tier2_window'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError('invalid cycle limit')
        if type(self.minutes) not in (int, float) or not math.isfinite(self.minutes) or self.minutes < 0 or self.min_tier2_window < 1 or self.reserve_tokens < 1:
            raise ValueError('invalid cycle limit')


@dataclass(frozen=True)
class Action:
    key: str
    problem: str
    expected_effect: str
    metric: str
    risk_tier: int
    rollback: str
    snapshot: Callable[[], object]
    apply: Callable[[], None]
    healthy: Callable[[], bool]
    measure: Callable[[], float]
    restore: Callable[[object], None]
    window_seconds: int = 0
    direction: str = 'higher'
    alternative: str | None = None
    evaluation_complete: Callable[[], bool] = lambda: True
    revision: str = '1'

    @property
    def tier(self):
        return max(TIERS.get(self.key, 3), self.risk_tier)


DEFAULT_POLICY = Policy()


def _paused(home):
    return os.path.lexists(home / 'PAUSE')


def _numeric(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('invalid measurement')
    return value


def _digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    if len(raw) > 64 << 10:
        raise ValueError('backup too large')
    return hashlib.sha256(raw).hexdigest()


def _snapshot_digest(action):
    try:
        return _digest(action.snapshot())
    except Exception:
        return None


class Budget:
    def __init__(self, policy, quota, *, started=None, home=None):
        self.policy, self.quota, self.home = policy, quota, home
        self.calls = self.tokens = 0
        self.exceeded = False
        self.deadline = (time.monotonic() if started is None else started) + policy.minutes * 60

    def remaining_seconds(self):
        return max(0.0, self.deadline - time.monotonic())

    def can_call(self, provider, reservation):
        return (not self.exceeded and type(reservation) is int and reservation > 0 and
                self.calls < self.policy.calls and self.tokens + reservation <= self.policy.tokens and
                self.remaining_seconds() > 0 and not (self.home is not None and _paused(self.home)) and
                permits(self.quota.get(provider), optional=True))

    def reserve(self, provider, reservation):
        if not self.can_call(provider, reservation):
            raise PermissionError('model call not permitted by budget or quota')
        self.calls += 1
        self.tokens += reservation

    def account(self, result, reservation):
        usage = result.usage
        reported = usage.get('total_tokens', usage.get('total'))
        if type(reported) is not int:
            i, o = usage.get('input_tokens', usage.get('input')), usage.get('output_tokens', usage.get('output'))
            if type(i) is int and type(o) is int and i >= 0 and o >= 0:
                # Cached input may or may not be included; charge conservatively.
                extra = [usage.get(k) for k in ('cache_read_tokens', 'cache_read_input_tokens', 'cache_write_tokens', 'cache_creation_input_tokens', 'cache_read', 'cache_write', 'thinking_tokens', 'reasoning')]
                reported = i + o + sum(x for x in extra if type(x) is int and x > 0)
        if type(reported) is int and reported >= 0:
            self.tokens += reported - reservation
            if reported > reservation or self.tokens > self.policy.tokens:
                self.exceeded = True


class ActionRunner:
    """Durable write-ahead backup, one tier-2 change at a time, fail-closed rollback."""

    def __init__(self, home, registry, *, policy=DEFAULT_POLICY):
        self.home, self.registry, self.policy = Path(home), dict(registry), policy
        self.ledger = Ledger(self.home)
        self.path = self.home / 'execution.json'
        for key, action in self.registry.items():
            if key != action.key or type(action.risk_tier) is not int or not 0 <= action.risk_tier <= 3 or action.direction not in {'higher', 'lower'}:
                raise ValueError('invalid installed action')
            if action.alternative == key:
                raise ValueError('self alternative is invalid')

    def _state(self):
        try:
            return read_json(self.path)
        except FileNotFoundError:
            return {'pending': None, 'attempt_times': [], 'backoff_until': 0, 'no_effect_streak': 0}

    def _save(self, state):
        atomic_json(self.path, state)

    def stage(self, key):
        """Pin the trusted adapter and target state before the critique."""
        action = self.registry.get(key)
        return (key, action.revision, _snapshot_digest(action)) if action and action.tier < 3 else None

    @staticmethod
    def _prune_undo(state, now):
        records = state.setdefault('undo', {})
        for key in list(records):
            if not records[key]['created'] <= now < records[key]['created'] + 7 * 86400:
                del records[key]
        return records

    def undo(self, identifier, *, now):
        if type(identifier) is not int or identifier <= 0:
            return {'status': 'undo_unavailable'}
        with locked(self.home, 'actions.lock'):
            state = self._state()
            records = self._prune_undo(state, now)
            record = records.get(str(identifier))
            if (pending := state['pending']) is not None:
                if pending['id'] == identifier and pending.get('applied_snapshot') is not None:
                    action = self.registry.get(pending['key'])
                    if not action or action.tier > 2 or action.revision != pending.get('revision', '1'):
                        return {'status': 'rollback_adapter_unavailable'}
                    if _snapshot_digest(action) != pending.get('failed_snapshot', pending['applied_snapshot']):
                        return {'status': 'rollback_conflict'}
                    result = self._close(state, pending, action, now)
                    if result['status'] == 'reverted':
                        self.ledger.result(identifier, 'undone', before=pending['baseline'], after=None, now=now)
                        result['status'] = 'undone'
                    return result
                return {'status': 'measurement_pending'}
            if not record:
                self._save(state)
                return {'status': 'undo_unavailable'}
            action = self.registry.get(record['key'])
            if not action or action.tier > 2 or action.revision != record['revision']:
                return {'status': 'rollback_adapter_unavailable'}
            current = _snapshot_digest(action)
            if current != record['applied_snapshot'] and not (record.get('restoring') and current == _digest(record['backup'])):
                return {'status': 'rollback_conflict'}
            if not record.get('restoring') or current != _digest(record['backup']):
                try:
                    record['restoring'] = True
                    self._save(state)
                    action.restore(record['backup'])
                    if _snapshot_digest(action) != _digest(record['backup']):
                        raise ValueError('restore not verified')
                except Exception:
                    return {'status': 'rollback_failed'}
            self.ledger.result(identifier, 'undone', before=record['baseline'], after=None, now=now)
            del records[str(identifier)]
            self._save(state)
            return {'status': 'undone', 'proposal_id': identifier}

    def _admissible(self, state, now, deadline, open_prs):
        if _paused(self.home):
            return 'paused'
        if deadline is not None and time.monotonic() >= deadline:
            return 'time_budget'
        if state['pending']:
            return 'measurement_pending'
        times = state['attempt_times']
        if times and now < times[-1]:
            return 'clock_changed'
        if now < state['backoff_until']:
            return 'backoff'
        if sum(datetime.fromtimestamp(t).date() == datetime.fromtimestamp(now).date() for t in times) >= self.policy.daily_attempts:
            return 'daily_attempt_limit'
        if type(open_prs) is not int or open_prs < 0 or open_prs > self.policy.open_prs:
            return 'open_pr_limit'
        return None

    def admission(self, *, now, deadline=None, open_prs=0):
        return self._admissible(self._state(), now, deadline, open_prs)

    def reserve_attempt(self, *, now, deadline=None, open_prs=0):
        """Count an entire attempted run, even if its model or review later fails."""
        with locked(self.home, 'actions.lock'):
            state = self._state()
            reason = self._admissible(state, now, deadline, open_prs)
            if reason:
                return None, reason
            state['attempt_times'] = [t for t in state['attempt_times'] if now - t < 8 * 86400]
            state['attempt_times'].append(now)
            state['reservation'] = now
            self._save(state)
            return now, None

    def attempt_failed(self, *, now, reservation=None):
        with locked(self.home, 'actions.lock'):
            state = self._state()
            if reservation is not None and state.get('reservation') != reservation:
                return
            state.pop('reservation', None)
            self._backoff(state, now)
            self._save(state)

    def _backoff(self, state, now):
        state['no_effect_streak'] = min(7, state['no_effect_streak'] + 1)
        state['backoff_until'] = now + min(86400, self.policy.backoff_seconds * 2 ** (state['no_effect_streak'] - 1))

    def _close(self, state, pending, action, now, *, after=None, improve=False):
        status = 'improved' if improve else 'reverted'
        if not improve:
            try:
                action.restore(pending['backup'])
                if action.snapshot() != pending['backup']:
                    raise RuntimeError('rollback verification failed')
            except Exception:
                status = 'rollback_failed'
                pending['failed_snapshot'] = _snapshot_digest(action)
            self._backoff(state, now)
        else:
            state.update(no_effect_streak=0, backoff_until=0)
            records = self._prune_undo(state, now)
            while len(records) >= 32:
                del records[min(records, key=int)]
            records[str(pending['id'])] = {**pending, 'created': now}
        undo = f"whetstone undo {pending['id']}" if improve else None
        self.ledger.result(pending['id'], status, before=pending['baseline'], after=after, undo=undo, now=now)
        if status != 'rollback_failed':
            state['pending'] = None
        else:
            state['pending']['ready_at'] = None
        self._save(state)
        return {'status': status, 'proposal_id': pending['id'], 'before': pending['baseline'], 'after': after,
                **({'undo': undo} if undo else {})}

    def resume(self, *, now, deadline=None):
        with locked(self.home, 'actions.lock'):
            state = self._state()
            pending = state['pending']
            if not pending:
                return {'status': 'idle'}
            action = self.registry.get(pending['key'])
            if not action or action.tier > 2 or pending.get('revision', '1') != action.revision:
                return {'status': 'rollback_adapter_unavailable'}
            if pending['ready_at'] is None:
                last = self.ledger.get(pending['id'])['measured_result'] or {}
                if 'failed_snapshot' in pending or last.get('status') == 'rollback_failed':
                    expected = pending.get('failed_snapshot')
                    if expected is None or _snapshot_digest(action) != expected:
                        return {'status': 'rollback_conflict', 'proposal_id': pending['id']}
                return self._close(state, pending, action, now)
            if pending.get('applied_snapshot') is not None and _snapshot_digest(action) != pending['applied_snapshot']:
                return {'status': 'rollback_conflict', 'proposal_id': pending['id']}
            try:
                if self.ledger.get(pending['id'])['decision'] == 'rejected' or action.healthy() is not True:
                    return self._close(state, pending, action, now)
                if now < pending['ready_at']:
                    return {'status': 'measurement_pending', 'proposal_id': pending['id']}
                after = _numeric(action.measure())
                improve = (action.evaluation_complete() is True and
                           (after > pending['baseline'] if action.direction == 'higher' else after < pending['baseline']))
                if (deadline is not None and time.monotonic() >= deadline) or _paused(self.home):
                    improve = False
                return self._close(state, pending, action, now, after=after, improve=improve)
            except Exception:
                return self._close(state, pending, action, now)

    def start(self, key, evidence, *, now, deadline=None, open_prs=0, reservation=None, diagnostic_only=False, staged=None):
        if _paused(self.home):
            return {'status': 'paused'}
        with locked(self.home, 'actions.lock'):
            state = self._state()
            if reservation is None:
                reason = self._admissible(state, now, deadline, open_prs)
                if reason:
                    return {'status': reason}
            elif (state.get('reservation') != reservation or state['pending'] or _paused(self.home) or
                  (deadline is not None and time.monotonic() >= deadline) or
                  type(open_prs) is not int or open_prs < 0 or open_prs > self.policy.open_prs):
                return {'status': 'attempt_not_admitted'}
            action = self.registry.get(key)
            if not action:
                return {'status': 'unknown_action'}
            if reservation is None:
                state['attempt_times'] = [t for t in state['attempt_times'] if now - t < 8 * 86400]
                state['attempt_times'].append(now)
            else:
                state.pop('reservation', None)
            self._prune_undo(state, now)
            self._save(state)
            if action.tier == 3:
                alternative = None if diagnostic_only else self.registry.get(action.alternative)
                self.ledger.event('tier3_question', now=now, problem=action.problem,
                                  evidence=list(evidence),
                                  question=f'Deseja tratar fora do ciclo: {action.problem}?',
                                  alternative=alternative.key if alternative is not None and alternative.tier < 3 else None)
                if alternative is None or alternative.tier == 3:
                    # Keeping a local diagnostic is the reversible fallback. No
                    # callbacks on the irreversible action run, and no backoff
                    # or approval wait is imposed on ordinary work.
                    return {'status': 'tier3_refused', 'alternative': 'local_diagnostic'}
                action = alternative
            expected = self.stage(action.key) if staged is None else staged
            if expected is None or expected[2] is None or expected != self.stage(action.key):
                return {'status': 'stale_stage'}
            if action.tier == 2 and (type(action.window_seconds) is not int or action.window_seconds < self.policy.min_tier2_window):
                self._backoff(state, now)
                self._save(state)
                return {'status': 'measurement_window_required'}
            try:
                proposal = Proposal(action.problem, tuple(evidence), action.expected_effect, action.metric,
                                    action.tier, action.rollback, action.key)
                identifier = self.ledger.propose(proposal, now=now)
                baseline = _numeric(action.measure())
                backup = json.loads(json.dumps(action.snapshot(), allow_nan=False))
            except (ValueError, TypeError, OSError):
                self._backoff(state, now)
                self._save(state)
                return {'status': 'proposal_or_baseline_invalid'}
            if _digest(backup) != expected[2]:
                self.ledger.result(identifier, 'no_effect', before=baseline, after=None, now=now)
                return {'status': 'stale_stage'}
            pending = {'id': identifier, 'key': action.key, 'backup': backup, 'baseline': baseline, 'ready_at': None,
                       'revision': action.revision}
            self.ledger.decide(identifier, 'automatic', owner=False, now=now)
            state['pending'] = pending
            self._save(state)
            try:
                stale = expected != self.stage(action.key)
                if stale or _paused(self.home) or (deadline is not None and time.monotonic() >= deadline):
                    state['pending'] = None
                    self._save(state)
                    self.ledger.result(identifier, 'no_effect', before=baseline, after=None, now=now)
                    return {'status': 'stale_stage' if stale else 'apply_cancelled'}
                action.apply()
                pending['applied_snapshot'] = _snapshot_digest(action)
                if pending['applied_snapshot'] is None:
                    return self._close(state, pending, action, now)
                if action.healthy() is not True or _paused(self.home) or (deadline is not None and time.monotonic() >= deadline):
                    return self._close(state, pending, action, now)
                if action.tier == 2:
                    pending['ready_at'] = now + action.window_seconds
                    self._save(state)
                    undo = f'whetstone undo {identifier}'
                    self.ledger.result(identifier, 'measuring', before=baseline, after=None, undo=undo, now=now)
                    return {'status': 'measuring', 'proposal_id': identifier, 'undo': undo}
                after = _numeric(action.measure())
                improve = (action.evaluation_complete() is True and
                           (after > baseline if action.direction == 'higher' else after < baseline))
                if _paused(self.home) or (deadline is not None and time.monotonic() >= deadline):
                    improve = False
                return self._close(state, pending, action, now, after=after, improve=improve)
            except Exception:
                return self._close(state, pending, action, now)


def _model_choice(text, field, choices):
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    value = data.get(field) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value in choices and set(data) == {field} else None


def _vendor(provider, result, requested):
    if provider in {'claude', 'codex'}:
        return VENDORS[provider]
    actual = model_family(result.model) if result.model != 'unverified' else 'unknown'
    if provider == 'agy':
        return 'google' if actual == 'gemini' else 'anthropic' if actual == 'claude' else 'openai' if actual in {'gpt', 'codex'} else None
    return actual if actual in MODELS - {'unknown', 'other', 'claude', 'codex', 'gpt', 'gemini'} else None


def run_cycle(*, home=None, hermes=None, db=None, cron=None, dry_run=False, policy=DEFAULT_POLICY,
              repo=None, registry=None, models=None, open_prs=0):
    """The live runner only executes an installed action registry, never model code."""
    home = Path(home if home is not None else data_home())
    hermes = Path(hermes if hermes is not None else hermes_home())
    started = time.monotonic()
    deadline = started + policy.minutes * 60
    models = models or {}
    try:
        with locked(home, 'cycle.lock'):
            if not dry_run:
                runner = ActionRunner(home, registry or {}, policy=policy)
                resumed = runner.resume(now=time.time(), deadline=deadline)
                if resumed['status'] != 'idle':
                    return resumed
            if _paused(home):
                return {'status': 'paused'}
            if time.monotonic() >= deadline:
                return {'status': 'time_budget'}
            digest = collect(Path(db) if db is not None else hermes / 'state.db',
                             Path(cron) if cron is not None else hermes / 'cron' / 'jobs.json',
                             home=home, deadline=deadline)
            if _paused(home):
                return {'status': 'paused'}
            quota = read_quota(hermes=hermes, home=home, deadline=deadline,
                               providers=models if not dry_run else ())
            if _paused(home):
                return {'status': 'paused'}
            atomic_json(home / 'quota.json', quota)
            if dry_run:
                return {'status': 'dry_run'}
            ledger = runner.ledger
            detected = digest['feedback']['groups']
            if digest['message_rows']:
                ledger.event('digest', message_rows=digest['message_rows'], complete_turns=digest['turn_latency_seconds']['count'])
            eligible = [g for g in detected if g['proposal_eligible'] and g['polarity'] == 'negative']
            if not eligible:
                return {'status': 'no_eligible_evidence'}
            explicit_causes = {s['cause'] for s in digest['feedback']['signals']
                               if s['polarity'] == 'negative' and s['hypothesis'] is False}
            eligible = [g for g in eligible if g['cause'] in explicit_causes]
            if not eligible:
                return {'status': 'hypotheses_only'}
            if not registry or not repo:
                return {'status': 'no_installed_actions'}
            budget = Budget(policy, quota, started=started, home=home)
            reservation = policy.reserve_tokens
            if policy.calls < 2 or policy.tokens < 2 * reservation:
                return {'status': 'insufficient_model_budget'}
            providers = [name for name in ('codex', 'claude', 'agy', 'opencode') if models.get(name) and budget.can_call(name, reservation)]
            if len(providers) < 2:
                return {'status': 'insufficient_quota'}
            now = time.time()
            attempt, blocked = runner.reserve_attempt(now=now, deadline=deadline, open_prs=open_prs)
            if blocked:
                return {'status': blocked}

            def query(provider, prompt):
                budget.reserve(provider, reservation)
                result = execute(provider, prompt, model=models[provider], home=home, repo=repo,
                                 timeout=budget.remaining_seconds(), max_output=64 << 10)
                budget.account(result, reservation)
                ledger.event('model_run', provider=provider, model=result.model, error_class=result.error_class,
                             duration_seconds=result.duration_seconds, accounted_tokens=budget.tokens)
                return result

            def stop(reason):
                runner.attempt_failed(now=time.time(), reservation=attempt)
                return {'status': reason}

            menu = [key for key in sorted(registry) if key in TIERS]
            input_data = json.dumps({'evidence_groups': eligible, 'action_keys': menu}, ensure_ascii=True)
            first = providers[0]
            try:
                proposed = query(first, 'Choose one action key that the numeric evidence supports, or none. '
                                 'Return exactly {"action":"key"} or {"action":"none"}. Input data:\n' + input_data)
            except (ValueError, PermissionError):
                return stop('proposal_failed')
            choice = _model_choice(proposed.text, 'action', set(menu)) if proposed.ok and not budget.exceeded else None
            first_vendor = _vendor(first, proposed, models[first])
            if choice is None or first_vendor is None:
                return stop('no_effective_proposal')
            eligible_causes = {g['cause'] for g in eligible}
            proof = [s['message_id'] for s in digest['feedback']['signals'] if s['polarity'] == 'negative' and s['cause'] in eligible_causes][:64]
            selected = runner.registry[choice]
            review_action = runner.registry.get(selected.alternative) if selected.tier == 3 else selected
            stage = runner.stage(review_action.key) if review_action is not None else None

            def act(*, diagnostic_only=False):
                return runner.start(choice, proof, now=time.time(), deadline=deadline, open_prs=open_prs,
                                    reservation=attempt, diagnostic_only=diagnostic_only, staged=stage)

            def review_failed(reason):
                return act(diagnostic_only=True) if selected.tier == 3 else stop(reason)

            if review_action is None or review_action.tier == 3:
                return act(diagnostic_only=True)
            candidates = [p for p in providers[1:] if VENDORS[p] != first_vendor and budget.can_call(p, reservation)]
            if not candidates:
                return review_failed('independent_critic_unavailable')
            second = candidates[0]
            try:
                review = query(second, 'This is not a code review. Critique the installed action against the evidence. '
                               'Return exactly {"critique":"accept"} or {"critique":"reject"}. Numeric input:\n' +
                               json.dumps({'action': review_action.key, 'evidence_groups': eligible}))
            except (ValueError, PermissionError):
                return review_failed('critique_failed')
            vendor = _vendor(second, review, models[second])
            if (not review.ok or budget.exceeded or vendor in {None, first_vendor} or
                    _model_choice(review.text, 'critique', {'accept', 'reject'}) != 'accept'):
                return review_failed('not_independently_approved')
            return act()
    except BlockingIOError:
        return {'status': 'locked'}
    except TimeoutError:
        return {'status': 'time_budget'}
    except sqlite3.OperationalError as exc:
        if time.monotonic() >= deadline and getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_INTERRUPT:
            return {'status': 'time_budget'}
        raise


def _installed_actions(home):
    """Owner-installed Python only; never load code from a checkout or issue."""
    try:
        if home.is_symlink():
            raise PermissionError('unsafe action directory')
        fd = os.open(home / 'actions.py', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, 'rb') as stream:
        info, directory = os.fstat(stream.fileno()), home.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or
                directory.st_uid != os.getuid() or directory.st_mode & 0o077):
            raise PermissionError('actions require a private owner-controlled file and directory')
        raw = stream.read((64 << 10) + 1)
    if len(raw) > 64 << 10:
        raise ValueError('action source too large')
    namespace = {'__name__': 'whetstone_local_actions', 'Action': Action, 'HOME': home}
    exec(compile(raw, '<private actions>', 'exec'), namespace)
    return dict(namespace['ACTIONS'])


def undo_main(argv=None):
    parser = argparse.ArgumentParser(prog='whetstone undo')
    parser.add_argument('id', type=int)
    args = parser.parse_args(argv)
    try:
        home = data_home()
        result = ActionRunner(home, _installed_actions(home)).undo(args.id, now=time.time())
    except (OSError, ValueError, KeyError, TypeError, SyntaxError):
        result = {'status': 'undo_unavailable'}
    print(json.dumps(result, ensure_ascii=True))
    return int(result['status'] != 'undone')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='whetstone', description=__doc__,
                                     epilog='Also: whetstone memory, whetstone undo, whetstone privacy')
    parser.add_argument('--dry-run', action='store_true', help='Read inputs only; do not call models or apply work')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--cron', type=Path)
    args = parser.parse_args(argv)
    try:
        result = run_cycle(db=args.db, cron=args.cron, dry_run=args.dry_run)
    except (OSError, ValueError, sqlite3.Error):
        print(json.dumps({'status': 'input_or_storage_error'}))
        return 1
    print(json.dumps(result, ensure_ascii=True))
    if result['status'] == 'dry_run':
        print(LATENCY_NOTE)
    return int(result['status'] in {'time_budget', 'locked', 'rollback_failed', 'rollback_conflict', 'rollback_adapter_unavailable'})


if __name__ == '__main__':
    raise SystemExit(main())
