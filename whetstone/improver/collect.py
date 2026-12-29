"""Bounded, read-only Hermes telemetry. Never emit transcript content."""

import argparse
import json
import math
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from ._private import atomic_json, data_home, hermes_home, private_dir, read_json
from .feedback import Detector, FeedbackQuestions, HUMAN, TOOLS, VENDORS, enum, groups, model_family
TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
ERRORS = {
    'timeout': r'\b(?:timeout|timed? out|deadline exceeded|etimedout)\b',
    'rate_limit': r'\b(?:429|rate.limit(?:ed|ing)?|quota.exceeded)\b',
    'permission': r'\b(?:403|permission denied|forbidden|not permitted|eacces|auto.denied)\b',
    'authentication': r'\b(?:401|unauthorized|invalid (?:api key|credentials)|not authenticated)\b',
    'not_found': r'\b(?:404|not found|no such file|enoent)\b',
    'network': r'\b(?:connection (?:refused|reset)|network error|dns failure|econnreset|econnrefused)\b',
    'cancelled': r'\b(?:cancelled|canceled|interrupted)\b',
    'invalid_input': r'\b(?:invalid (?:argument|input)|bad request|validation error)\b',
}
LATENCY_NOTE = ('Elapsed between persisted human user and final assistant rows, not time to first token '
                'or delivery. Includes intervening tool/model/wait time without distinguishing them; '
                'missing, superseded, interrupted and unfinished responses are not measured. '
                'The newest final row in an open turn is provisional.')


def error_class(text, fallback='other_error'):
    text = str(text)[:4096].casefold()
    return next((k for k, pattern in ERRORS.items() if re.search(pattern, text)), fallback)


def _object(raw):
    if raw and raw.startswith('<untrusted_tool_result source="') and raw.rstrip().endswith('</untrusted_tool_result>'):
        header, sep, body = raw.partition('\n\n')
        if sep and len(header) <= 1024 and re.fullmatch(r'<untrusted_tool_result source="[a-zA-Z0-9_.:-]+">\n[^<>\n]*', header):
            raw = body.rstrip()[:-len('</untrusted_tool_result>')].rstrip()
    if raw and raw.lstrip().startswith('{'):
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (ValueError, RecursionError):
            pass
    return {}


def _tool_error(text, data):
    error = data.get('error') or data.get('errors')
    code = data.get('exit_code', data.get('returncode'))
    status = str(data.get('status', '')).casefold()
    if error or data.get('is_error') is True or data.get('success') is False or status in {'error', 'failed', 'failure', 'timeout', 'cancelled'} or (type(code) is int and code != 0):
        return error_class(error or f'{status} {data.get("stderr") or data.get("output", "")}', 'nonzero_exit' if code else 'tool_error')
    if not data and re.match(r'\s*(?:error\b\s*:|traceback \(|tool execution failed\b)', text, re.I):
        return error_class(text, 'tool_error')
    return None


def _cron_id(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{1,36}', value.replace('-', '')):
        raw = value.replace('-', '')
        return [len(raw), int(raw, 16)]
    return None


def _rate(n, d):
    return round(n / d, 6) if d else None


def _cron(path):
    try:
        jobs = read_json(path)
        jobs = jobs.get('jobs') if isinstance(jobs, dict) else jobs
        if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
            raise ValueError('unexpected jobs format')
    except (OSError, ValueError, RecursionError):
        return {'status': 'unknown', 'jobs': None, 'failed': []}
    failed = []
    for job in jobs:
        status = str(job.get('last_status')).casefold()
        if status in {'error', 'failed', 'failure', 'timeout', 'cancelled', 'canceled'}:
            failed.append({'job_id': _cron_id(job.get('id')), 'error_class': error_class(job.get('last_error') or status)})
    return {'status': 'observed', 'jobs': len(jobs), 'failed': failed}


MESSAGES = '''
SELECT id, role, timestamp, tool_name, finish_reason,
       CASE WHEN role IN ('user','tool') THEN substr(content,1,65536) END AS preview,
       CASE WHEN role='tool' THEN length(CAST(content AS BLOB)) END AS size_bytes,
       CASE WHEN role='assistant' THEN coalesce(content,'') != '' AND
                     trim(coalesce(tool_calls,'')) IN ('','[]','null') END AS no_calls
FROM messages WHERE session_id = ? AND id > ? AND id <= ?
  AND timestamp >= ? AND timestamp <= ?
  AND coalesce(_compressed_summary,0) = 0
  AND (coalesce(active,1) = 1 OR coalesce(compacted,0) = 1)
ORDER BY timestamp,id
'''


def collect(database: Path, cron: Path, *, home: Path | None = None, now: float | None = None,
            lookback_seconds: float = 7 * 86400, max_message_ids: int = 75000,
            oversized_bytes: int = 32000, incremental: bool = True,
            persist: bool = True, deadline: float | None = None) -> dict:
    """Collect a bounded snapshot; by default persist a last-seen ID with the digest.

    Later calls count new rows while re-reading limited context for changed
    sessions so turns can span runs. The database is not modified. A time or
    ID cutoff may omit the start of exceptionally long/old turns.
    """
    now = time.time() if now is None else now
    if not all(math.isfinite(x) and x > 0 for x in (lookback_seconds, max_message_ids, oversized_bytes)):
        raise ValueError('collector bounds must be finite and positive')
    home = Path(home if home is not None else data_home())
    database = Path(database).resolve(strict=True)
    identity = database.stat()
    db_id = [identity.st_dev, identity.st_ino]
    prior = {}
    if incremental:
        try:
            previous = read_json(home / 'digest.json')
            cursor = previous['cursor']
            if cursor['database'] == db_id and type(cursor['last_message_id']) is int:
                prior = cursor
        except (OSError, ValueError, KeyError, TypeError):
            pass
    start = now - lookback_seconds
    tallies, failures, sources, token_totals = Counter(), Counter(), Counter(), Counter()
    model_mix = defaultdict(Counter)
    latencies, signals = [], []
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if deadline is not None:
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 2000)
        conn.execute('BEGIN')
        last = conn.execute('SELECT coalesce(max(id),0) FROM messages').fetchone()[0]
        floor = max(0, last - max_message_ids)
        seen = prior.get('last_message_id', 0)
        after = max(floor, seen if seen <= last else 0)
        sessions = conn.execute('''
            SELECT DISTINCT session_id FROM messages
            WHERE id > ? AND id <= ? AND timestamp >= ? AND timestamp <= ?
        ''', (after, last, start, now))
        for (sid,) in sessions:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('collector deadline')
            session = conn.execute('SELECT rowid AS session_number,source,model,parent_session_id,' + ','.join(TOKEN_FIELDS) +
                                   ' FROM sessions WHERE id=?', (sid,)).fetchone()
            if session is None:
                continue
            source, model = session['source'], model_family(session['model'])
            human = source in HUMAN and not session['parent_session_id']
            detector = Detector(session['session_number'], model, source, delegated=not human)
            new_rows = completed = skill_count = 0
            user_time = final_time = final_id = None
            last_error = None

            def finish_turn():
                nonlocal completed
                if user_time is not None and final_id is not None and final_id > after and final_time >= user_time:
                    completed += 1
                    latencies.append(final_time - user_time)
                    tallies['skills_in_completed_turns'] += skill_count

            for row in conn.execute(MESSAGES, (sid, floor, last, start, now)):
                row_id, role, ts, tool, reason, text, size, no_calls = row
                is_new = row_id > after
                new_rows += is_new
                if role == 'user':
                    if not human or not (text or '').strip() or text.lstrip().startswith('['):
                        continue
                    finish_turn()
                    user_time, final_time, final_id, skill_count, last_error = ts, None, None, 0, None
                    found = detector.user(text, row_id, ts)
                    if is_new:
                        tallies['human_rows'] += 1
                        signals.extend(found)
                elif role == 'assistant' and user_time is not None:
                    final = bool(no_calls and reason in (None, '', 'stop', 'end_turn', 'completed'))
                    if final:
                        final_id, final_time = row_id, ts
                    else:
                        final_id, final_time = None, None
                    found = detector.assistant(row_id, ts, final=final, reason=reason)
                    if is_new:
                        signals.extend(found)
                elif role == 'tool':
                    data = _object(text)
                    tool = enum(tool, TOOLS)
                    failure = _tool_error(text or '', data)
                    skill = None
                    if tool == 'skill_view' and not failure and user_time is not None:
                        skill_count += 1
                        skill = (data.get('name') if isinstance(data.get('name'), str) else None) or 'unknown'
                    detector.tool(tool, error=failure, skill=skill, timestamp=ts)
                    key = (tool, failure) if failure else None
                    if is_new:
                        tallies['tool_outputs'] += 1
                        tallies['oversized'] += (size or 0) > oversized_bytes
                        if failure:
                            failures[(tool, failure)] += 1
                            tallies['repeated'] += key == last_error
                    last_error = key
            finish_turn()
            if not new_rows:
                continue
            tallies['message_rows'] += new_rows
            sources[source if human else 'non_human'] += 1
            if human and completed:
                token_totals.update({x: session[x] or 0 for x in TOKEN_FIELDS})
            query = ('SELECT model,billing_provider,api_call_count,' + ','.join(TOKEN_FIELDS) +
                     ' FROM session_model_usage WHERE session_id=?')
            mix = set()
            for row in conn.execute(query, (sid,)):
                key = (model_family(row['model']), enum(row['billing_provider'], VENDORS))
                mix.add(key)
                model_mix[key].update({x: row[x] or 0 for x in ('api_call_count', *TOKEN_FIELDS)})
            for key in mix or {(model, 'unknown')}:
                model_mix[key]['sessions'] += 1
    latencies.sort()
    turns = len(latencies)
    nfail = sum(failures.values())
    quantile = lambda p: round(latencies[math.ceil(p * turns) - 1], 3) if turns else None
    feedback_changes = FeedbackQuestions(home).changes()
    ordered_signals = sorted(signals, key=lambda signal: (signal.message_id, signal.pattern))
    digest = {
        'schema_version': 1, 'observed_at_epoch': now, 'window_start_epoch': start,
        'cursor': {'database': db_id, 'last_message_id': last}, 'after_message_id': after,
        'message_rows': tallies['message_rows'], 'human_user_rows': tallies['human_rows'],
        'sessions_by_source': dict(sources),
        'turn_latency_seconds': {'count': turns, 'p50': quantile(.50), 'p95': quantile(.95), 'method': 'persisted_user_to_final_assistant'},
        'tokens': {'session_totals': {x: token_totals[x] for x in TOKEN_FIELDS},
                   'session_totals_per_observed_turn': {x: _rate(token_totals[x], turns) for x in TOKEN_FIELDS},
                   'cache_read_over_input': _rate(token_totals['cache_read_tokens'], token_totals['input_tokens']),
                   'scope': 'human_session_lifetime_proxy'},
        'model_mix': [{'model': model, 'billing_provider': vendor, 'sessions': counts['sessions'],
                       'api_calls': counts['api_call_count'], **{x: counts[x] for x in TOKEN_FIELDS}}
                      for (model, vendor), counts in sorted(model_mix.items())],
        'model_mix_scope': 'observed_session_lifetime',
        'tools': {'outputs': tallies['tool_outputs'], 'failures': nfail, 'failure_rate': _rate(nfail, tallies['tool_outputs']),
                  'repeated_failures': tallies['repeated'], 'repeat_scope': 'adjacent_same_tool_and_error',
                  'oversized': tallies['oversized'], 'oversized_threshold_bytes': oversized_bytes,
                  'failure_detection': 'bounded_structured_or_leading_marker',
                  'classes': [{'tool': t, 'error_class': e, 'count': n} for (t, e), n in sorted(failures.items())]},
        'skills': {'loads_in_completed_turns': tallies['skills_in_completed_turns'],
                   'loads_per_completed_turn': _rate(tallies['skills_in_completed_turns'], turns),
                   'scope': 'successful_observed_skill_view'},
        'corrections': [{'session_id': s.session_id, 'message_id': s.message_id, 'pattern': s.pattern}
                        for s in ordered_signals if s.kind in {'correction', 'repeated_instruction', 'rework'}],
        'feedback': {'signals': [s.as_dict() for s in ordered_signals], 'groups': groups(ordered_signals),
                     'answered_question_effects': feedback_changes},
        'cron': _cron(Path(cron)),
    }
    if persist:
        atomic_json(private_dir(home) / 'digest.json', digest)
    return digest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=hermes_home() / 'state.db')
    parser.add_argument('--cron', type=Path, default=hermes_home() / 'cron' / 'jobs.json')
    parser.add_argument('--snapshot', action='store_true', help='Ignore the prior cursor')
    args = parser.parse_args(argv)
    collect(args.db, args.cron, incremental=not args.snapshot)
    print('Private digest written.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
