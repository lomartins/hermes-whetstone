"""Private proposal ledger. Model output never decides owner authority."""

import math
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from ._private import atomic_json, data_home, locked, read_json


@dataclass(frozen=True)
class Proposal:
    problem: str
    evidence: tuple[str | int, ...]
    expected_effect: str
    metric: str
    risk_tier: int
    rollback: str
    action_key: str = ''

    def __post_init__(self):
        if type(self.risk_tier) is not int or not 0 <= self.risk_tier <= 3:
            raise ValueError('invalid risk tier')
        if not self.evidence or len(self.evidence) > 64 or any(type(item) not in (int, str) for item in self.evidence):
            raise ValueError('proposal needs bounded evidence references')
        for value in (self.problem, self.expected_effect, self.metric, self.rollback, self.action_key, *self.evidence):
            if isinstance(value, str) and len(value) > 1000:
                raise ValueError('proposal field exceeds limit')
        if not all(isinstance(s, str) and s.strip() for s in (self.problem, self.expected_effect, self.metric, self.rollback)):
            raise ValueError('proposal fields are required')


class Ledger:
    def __init__(self, home=None):
        self.home = Path(home if home is not None else data_home())
        self.path = self.home / 'proposals.json'

    def load(self):
        try:
            return read_json(self.path)
        except FileNotFoundError:
            return {'proposals': {}, 'events': []}

    def _event(self, state, kind, at, **fields):
        event = {'seq': 1 + len(state['events']), 'at_epoch': at, 'kind': kind, **fields}
        state['events'].append(event)
        atomic_json(self.path, state)
        return event

    def event(self, kind, *, now=None, **fields):
        """Append trusted runtime evidence, not raw model output."""
        with locked(self.home, 'proposals.lock'):
            return self._event(self.load(), kind, time.time() if now is None else now, **fields)

    @staticmethod
    def _matching(state, proposal):
        return (item for item in state['proposals'].values()
                if (item['problem'], item['metric'], item['action_key']) == (proposal.problem, proposal.metric, proposal.action_key))

    def propose(self, proposal: Proposal, *, now=None):
        with locked(self.home, 'proposals.lock'):
            state = self.load()
            existing = list(self._matching(state, proposal))
            rejected = [p for p in existing if p['decision'] == 'rejected']
            old_evidence = {ref for previous in rejected for ref in previous['evidence']}
            if rejected and not (set(proposal.evidence) - old_evidence):
                raise ValueError('rejected proposal requires independent new evidence')
            if any(p['decision'] != 'rejected' and set(p['evidence']) == set(proposal.evidence) for p in existing):
                raise ValueError('proposal already recorded')
            identifier = 1 + len(state['proposals'])
            state['proposals'][str(identifier)] = {**asdict(proposal), 'id': identifier, 'decision': 'pending',
                                                  'decision_by_owner': False, 'measured_result': None,
                                                  'dissent_recorded': False}
            self._event(state, 'proposal', time.time() if now is None else now, proposal_id=identifier)
            return identifier

    def get(self, identifier):
        return self.load()['proposals'][str(identifier)]

    def decide(self, identifier, decision, *, owner: bool, now=None):
        if decision not in {'approved', 'rejected', 'automatic', 'refused'}:
            raise ValueError('unknown decision')
        if decision in {'approved', 'rejected'} and owner is not True:
            raise PermissionError('only the owner may give an owner decision')
        if owner and decision not in {'approved', 'rejected'}:
            raise ValueError('invalid owner decision')
        with locked(self.home, 'proposals.lock'):
            state = self.load()
            item = state['proposals'][str(identifier)]
            if item['decision_by_owner']:
                if owner and item['decision'] == decision:
                    return
                raise PermissionError('owner decision is immutable; submit a new proposal')
            if item['risk_tier'] == 3 and decision == 'automatic':
                raise PermissionError('tier three cannot run automatically')
            item.update(decision=decision, decision_by_owner=owner)
            self._event(state, 'decision', time.time() if now is None else now, proposal_id=identifier,
                        decision=decision)

    def dissent(self, identifier, evidence, *, now=None):
        if not evidence:
            raise ValueError('dissent requires evidence')
        with locked(self.home, 'proposals.lock'):
            state = self.load()
            item = state['proposals'][str(identifier)]
            if not item['decision_by_owner'] or item['dissent_recorded']:
                return False
            item['dissent_recorded'] = True
            self._event(state, 'dissent', time.time() if now is None else now, proposal_id=identifier,
                        evidence=list(evidence))
            return True

    def result(self, identifier, result, *, before, after, now=None, undo=None):
        if result not in {'measuring', 'improved', 'reverted', 'rollback_failed', 'no_effect', 'undone'}:
            raise ValueError('unknown outcome')
        if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in (before, after)):
            raise ValueError('numeric measurements required')
        if result == 'improved' and (before is None or after is None or before == after or undo != f'whetstone undo {identifier}'):
            raise ValueError('improvement requires a complete comparison and an undo command')
        fields = {'undo': undo} if undo is not None else {}
        with locked(self.home, 'proposals.lock'):
            state = self.load()
            item = state['proposals'][str(identifier)]
            item['measured_result'] = {'status': result, 'before': before, 'after': after, **fields}
            self._event(state, result, time.time() if now is None else now, proposal_id=identifier,
                        before=before, after=after, **fields)
