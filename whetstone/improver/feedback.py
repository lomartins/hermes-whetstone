"""Local feedback detection and question policy; never sends a message."""

import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ._private import atomic_json, data_home, locked, read_json

HUMAN = frozenset({'local', 'telegram', 'gui', 'cli', 'tui'})
TOOLS = frozenset({'terminal', 'execute_code', 'search_files', 'read_file', 'write_file', 'patch',
                   'skill_view', 'skill_manage', 'todo_list', 'delegate_task', 'browser_exec',
                   'web_search', 'web_extract', 'tool_call', 'tool_describe', 'process_manage',
                   'vision_analyze', 'session_search', 'tool_search', 'browser', 'git', 'other'})
SKILLS = frozenset({'hermes-agent', 'github', 'other', 'unknown'})
MODELS = frozenset({'claude', 'codex', 'gemini', 'deepseek', 'grok', 'qwen', 'kimi', 'glm',
                    'minimax', 'llama', 'mistral', 'doubao', 'gpt', 'other', 'unknown'})
VENDORS = frozenset({'anthropic', 'openai', 'openai-codex', 'google', 'antigravity', 'opencode-go',
                     'openrouter', 'nous', 'ollama', 'deepseek', 'copilot', 'zai', 'other', 'unknown'})


def feedback_counts(feedback):
    """Count candidates separately from authority to act; never echo private text."""
    signals = feedback['signals']
    return {'signals': len(signals),
            'negative': sum(s.get('polarity') == 'negative' for s in signals),
            'direct_negative': sum(s.get('polarity') == 'negative' and s.get('hypothesis') is False for s in signals),
            'eligible_groups': sum(g.get('proposal_eligible') is True for g in feedback['groups'])}


def enum(value, choices):
    return value if isinstance(value, str) and value in choices else 'other' if value else 'unknown'


def model_family(value):
    if not isinstance(value, str) or not value:
        return 'unknown'
    for label, expr in (('codex', r'\bcodex\b'), ('gpt', r'\bgpt[-\d]')):
        if re.search(expr, value.casefold()):
            return label
    for label in sorted(MODELS - {'codex', 'gpt', 'other', 'unknown'}):
        if re.search(r'\b' + label + r'[-.\d]', value.casefold()):
            return label
    return enum(value, MODELS)


PATTERNS = (
    ('correction', 'wrong_request_pt', r'^(?:(?:nao|olha|veja|mas|calma)[,!. ]+)?(?:nao (?:foi|era) isso|nao (?:foi|e) o que (?:eu )?pedi|voce entendeu errado)\b'),
    ('correction', 'wrong_request_en', r"^(?:(?:no|well|but|actually)[,!. ]+)?(?:(?:that(?:'s| is)|this (?:is|was)) )?(?:not what i (?:asked|meant|requested)|you (?:misunderstood|got (?:it|that) wrong))\b"),
    ('correction', 'explicit_correction_pt', r'^(?:a resposta esta errada|o correto e|voce (?:errou|fez errado|ignorou o que eu pedi)|na verdade[, ]+eu pedi)\b'),
    ('correction', 'explicit_correction_en', r"^(?:you (?:made a mistake|ignored my (?:request|instruction)|used the wrong)|your answer is wrong|i asked for .{1,80}, not)\b"),
    ('repeated_instruction', 'already_told_pt', r'^(?:(?:mas|olha|eu)[, ]+)?(?:ja (?:te )?(?:disse|falei|pedi)|como eu ja (?:disse|pedi))\b'),
    ('repeated_instruction', 'already_told_en', r"^(?:i (?:already told you|already asked (?:you|for))|as i (?:already )?(?:said|asked))\b"),
    ('complaint', 'complaint_pt', r'^(?:isso (?:nao funcionou|continua (?:errado|falhando)|ficou (?:ruim|errado))|nao (?:funcionou|deu certo)|voce (?:nao fez|nao respondeu|nao seguiu))\b'),
    ('complaint', 'complaint_en', r"^(?:(?:this|that|it) (?:didn.t work|doesn.t work|still doesn.t work|failed again|is still (?:wrong|broken))|you (?:didn.t (?:do|follow|answer)|missed my))\b"),
    ('praise', 'praise_pt', r'^(?:funcionou (?:perfeitamente|certinho)|ficou (?:otimo|excelente|perfeito|muito bom)|era exatamente isso|era isso que (?:eu )?queria|mandou bem)\b'),
    ('praise', 'praise_en', r"^(?:(?:that|it|this) (?:worked perfectly|works perfectly|is exactly what i (?:wanted|needed))|you nailed it|great work|well done)\b"),
    ('rework', 'redo_pt', r'^(?:desfaca (?:isso|isto|a |o )|reverta (?:isso|isto|a |o )|refaca|faca (?:isso )?de novo|corrija (?:isso|isto))\b'),
    ('rework', 'redo_en', r'^(?:undo (?:this|that|the)|revert (?:this|that|the)|redo (?:this|it|the)|do it again|correct (?:this|that))\b'),
)
PATTERNS = tuple((kind, name, re.compile(expr)) for kind, name, expr in PATTERNS)
CUES = (
    ('format', re.compile(r'\b(?:formato|formatting|format|markdown|json|csv|tabela|table|layout|estilo|style|tom|tone)\b')),
    ('latency', re.compile(r'\b(?:lento|demorou|slow|timeout|latency|latencia|stuck|travou)\b')),
    ('tool_failure', re.compile(r'\b(?:tool|ferramenta|falh\w*|erro\w*|broke|broken|failed|crash\w*)\b')),
    ('correctness', re.compile(r'\b(?:wrong|errad\w*|incorrect|incorret\w*|bug|regress\w*)\b')),
)
STOP = frozenset('is a an it of and are the those these to can you could would please could tell for me my in on about this that do what with e a o as os um uma no na nos nas por me para voce pode favor eu te de da do dos das em isto isso este esse sobre que como ou ja'.split())


def fold(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text.casefold())
                   if unicodedata.category(c) not in {'Mn', 'Me', 'Cf'}).replace('’', "'")


NOTICE = re.compile(
    r'(?im)^\s*\[(?:ASYNC DELEGATION\b|OUT-OF-BAND USER MESSAGE\b|CONTEXT COMPACTION\b)'
    r'|\A\s*(?:the )?(?:background )?(?:agent|subagent|worker|task)\b[^\n]{0,140}'
    r'\b(?:finished|completed) successfully\b'
)


def generated_notice(raw):
    return isinstance(raw, str) and bool(NOTICE.search(raw[:4000]))


def spoken_text(raw):
    """Conservative first-person narration before any quoted/pasted payload."""
    if not isinstance(raw, str) or not raw.strip() or generated_notice(raw):
        return ''
    raw = raw.lstrip()
    if raw[0] in '[{"\'“‘>`<' or raw.startswith(('~~~', '---\n', 'diff --git ', '    ')):
        return ''
    kept = []
    for line in raw[:4000].splitlines():
        text = fold(line.strip())
        if not text:
            if kept:
                break
            continue
        if line[:1] == '\t' or line.startswith('    ') or text.startswith(('>', '```', '~~~', '[', '{', '---', '###', '"', "'")):
            break
        if re.match(r'^(?:(?:here(?: is|.s)|below is|segue|abaixo|copiei|paste|forwarded)\b.*(?:text|document|log|prompt|conversation|texto|transcri|resposta)|(?:document|documento|log|transcript|output|texto|ocr|prompt)\b.*[:：]|(?:user|assistant|system|developer|tool):)', text):
            break
        kept.append(text)
        if len(kept) >= 3:
            break
    return ' '.join(kept)[:1600]


def _words(text):
    return frozenset(w for w in re.findall(r'\b[a-z0-9]{3,}\b', text) if w not in STOP)


@dataclass(frozen=True)
class Signal:
    session_id: int
    message_id: int
    kind: str
    pattern: str
    cause: str
    polarity: str
    confidence: float
    hypothesis: bool
    model: str
    tools: tuple[str, ...]
    skills: tuple[str, ...]

    def as_dict(self):
        obj = asdict(self)
        obj['tools'], obj['skills'] = list(self.tools), list(self.skills)
        return obj


class Detector:
    """Process one session at a time. Keep only bounded word sets in memory."""

    def __init__(self, session_id, model, source, *, delegated=False):
        if type(session_id) is not int or session_id <= 0:
            raise ValueError('feedback requires a positive numeric session ID')
        self.session_id, self.model = session_id, model_family(model)
        self.human = source in HUMAN and not delegated
        self.start = self.updated = None
        self.words = frozenset()
        self.responded = self.failed_tool = False
        self.tools, self.skills = set(), set()
        self.abandoned = False

    def _cause(self, text, default='scope'):
        for cause, pattern in CUES:
            if pattern.search(text):
                return cause
        return 'tool_failure' if self.failed_tool else default

    def _signal(self, message_id, kind, pattern, cause, confidence, *, weak=False):
        return Signal(self.session_id, message_id, kind, pattern, cause,
                      'positive' if kind == 'praise' else 'negative', confidence, weak,
                      self.model, tuple(sorted(self.tools)), tuple(sorted(self.skills)))

    def user(self, raw, message_id, timestamp):
        if not self.human:
            return []
        text = spoken_text(raw)
        if not text:
            return []
        words = _words(text)
        found = []
        for kind, name, pattern in PATTERNS:
            if (kind != 'rework' or self.responded) and pattern.search(text):
                weak = kind == 'rework'
                confidence = {'rework': .62, 'complaint': .84, 'praise': .90, 'correction': .97, 'repeated_instruction': .92}[kind]
                default = 'rework' if weak else 'scope'
                found.append(self._signal(message_id, kind, name, self._cause(text, default), confidence, weak=weak))
                break
        if not found and self.start is not None and self.updated is not None and len(raw[:4000].strip()) <= 3 * len(text):
            recent = 0 <= timestamp - self.updated <= 600
            shared = len(words & self.words)
            if self.responded and recent and words != self.words and shared >= 4 and shared / len(words | self.words) >= .70:
                found.append(self._signal(message_id, 'rephrased_request', 'word_overlap', 'scope', .57, weak=True))
            elif not self.responded and self.tools and self.updated - self.start >= 120 and timestamp - self.updated >= 1800:
                found.append(self._signal(message_id, 'abandoned', 'long_unanswered_turn', 'latency', .50, weak=True))
        self.start = self.updated = timestamp
        self.words = words
        self.responded = self.failed_tool = self.abandoned = False
        self.tools.clear()
        self.skills.clear()
        return found

    def tool(self, name, *, error=False, skill=None, timestamp=None):
        if self.human and self.start is not None:
            self.tools.add(enum(name, TOOLS))
            self.failed_tool |= bool(error)
            if skill:
                self.skills.add(enum(skill, SKILLS))
            if timestamp is not None:
                self.updated = timestamp

    def assistant(self, message_id, timestamp, *, final=False, reason=None):
        if not self.human or self.start is None:
            return []
        self.updated = timestamp
        self.responded = final
        if reason in {'interrupted', 'cancelled', 'canceled', 'aborted'}:
            return [self._signal(message_id, 'interrupted', 'recorded_interrupt', self._cause('', 'latency'), .63, weak=True)]
        return []


def groups(signals):
    grouped = defaultdict(list)
    for signal in signals:
        grouped[(signal.cause, signal.polarity)].append(signal)
    return [{'cause': cause, 'polarity': polarity, 'signals': len({(s.session_id, s.message_id) for s in members}),
             'independent_sessions': len({s.session_id for s in members}),
             'proposal_eligible': len({s.session_id for s in members}) >= 2 or any(s.kind == 'correction' and not s.hypothesis for s in members),
             'may_change_behavior': False}
            for (cause, polarity), members in sorted(grouped.items())]


QUESTIONS = {
    'tool_failure': 'Did the last tool result solve the problem?',
    'format': 'Should I use the last result’s format again?',
    'scope': 'Did the last result address your request?',
    'correctness': 'Was the last result correct?',
    'latency': 'Was the last result still useful when it arrived?',
    'rework': 'Did the revised result resolve the problem?',
}
EFFECTS = {'pending', 'no_change', 'proposal_recorded', 'improvement_applied', 'improvement_reverted'}


class FeedbackQuestions:
    """Caller supplies authenticated owner-chat and task state, not model assertions."""

    def __init__(self, home=None):
        self.home = Path(home if home is not None else data_home())
        self.path = self.home / 'feedback.json'

    def _load(self):
        try:
            return read_json(self.path)
        except FileNotFoundError:
            return {'enabled': True, 'asks': [], 'backoff_until': 0, 'ignored': 0, 'next_id': 1}

    def _write(self, state):
        atomic_json(self.path, state)

    def _check_time(self, now):
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('now must be an aware local datetime')
        return now.timestamp()

    def _within_active_hours(self, hour):
        """Opt in via private feedback-policy.json; bounds are local hours."""
        try:
            start, end = read_json(self.home / 'feedback-policy.json', max_bytes=4096)['active_hours']
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return False
        return (type(start) is int and type(end) is int and 0 <= start < end <= 24 and
                start <= hour < end)

    def set_enabled(self, enabled: bool):
        if type(enabled) is not bool:
            raise ValueError('enabled must be boolean')
        with locked(self.home, 'feedback.lock'):
            state = self._load()
            state['enabled'] = enabled
            self._write(state)

    def offer(self, *, now, owner_chat, active, recent_result_id, result_age_seconds, cause, consequential):
        """Return one draft after policy checks. Creation starts the ask clock."""
        t = self._check_time(now)
        if not (owner_chat is True and active is False and consequential is True and cause in QUESTIONS and
                type(recent_result_id) is int and recent_result_id > 0 and
                type(result_age_seconds) in (int, float) and math.isfinite(result_age_seconds) and
                0 <= result_age_seconds <= 2 * 86400 and self._within_active_hours(now.hour)):
            return None
        with locked(self.home, 'feedback.lock'):
            state = self._load()
            history = state['asks']
            if not state['enabled'] or t < state['backoff_until'] or (history and t < history[-1]['offered_at']):
                return None
            if history and history[-1]['status'] == 'pending':
                if t < history[-1]['offered_at'] + 86400:
                    return None
                history[-1]['status'] = 'ignored'
                state['ignored'] += 1
                if state['ignored'] == 2:
                    state['backoff_until'] = history[-1]['offered_at'] + 15 * 86400
                    state['ignored'] = 0
                self._write(state)
                if t < state['backoff_until']:
                    return None
            today = now.date()
            if any(datetime.fromtimestamp(item['offered_at'], now.tzinfo).date() == today for item in history):
                return None
            if sum(t - item['offered_at'] < timedelta(days=7).total_seconds() for item in history) >= 3:
                return None
            item = {'id': state['next_id'], 'result_message_id': recent_result_id, 'cause': cause,
                    'offered_at': t, 'status': 'pending'}
            state['next_id'] += 1
            history.append(item)
            self._write(state)
            return {'id': item['id'], 'result_message_id': recent_result_id,
                    'question': QUESTIONS[cause], 'choices': ['yes', 'no']}

    def answer(self, question_id, answer, *, message_id, owner_chat, now):
        t = self._check_time(now)
        answer = fold(answer.strip()) if isinstance(answer, str) else ''
        answer = {'yes': 'yes', 'sim': 'yes', 'no': 'no', 'nao': 'no'}.get(answer)
        if owner_chat is not True or not answer or type(question_id) is not int or type(message_id) is not int or message_id <= 0:
            return False
        with locked(self.home, 'feedback.lock'):
            state = self._load()
            if not state['asks']:
                return False
            item = state['asks'][-1]
            if item['id'] != question_id or item['status'] != 'pending' or not item['offered_at'] <= t < item['offered_at'] + 86400:
                return False
            item.update(status='answered', answer=answer, answer_message_id=message_id, answered_at=t, effect='pending')
            state['ignored'] = 0
            self._write(state)
            return True

    def record_effect(self, question_id, effect):
        if effect not in EFFECTS - {'pending'}:
            raise ValueError('unknown feedback effect')
        with locked(self.home, 'feedback.lock'):
            state = self._load()
            for item in state['asks']:
                if item['id'] == question_id and item['status'] == 'answered' and item['effect'] == 'pending':
                    item['effect'] = effect
                    self._write(state)
                    return True
            return False

    def changes(self):
        keys = ('id', 'result_message_id', 'cause', 'answer', 'answer_message_id', 'effect')
        return [{key: item[key] for key in keys} for item in self._load()['asks'] if item['status'] == 'answered']
