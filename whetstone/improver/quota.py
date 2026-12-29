"""Normalize the most constrained observed subscription window, never guess."""

import math
import os
import re
import time
from datetime import datetime
from pathlib import Path

from ._private import atomic_json, data_home, hermes_home, locked, read_json
from .executors import _events, capture, claude_command

MAX_AGE_SECONDS = 900
CLAUDE_PROBE_INTERVAL = 3600


def _age(value):
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _epoch(value):
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    if isinstance(value, str) and value:
        try:
            t = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return t.timestamp() if t.tzinfo is not None else None
        except (ValueError, OSError, OverflowError):
            pass
    return None


def _pct(value):
    return float(value) if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100 else None


def _window(remaining, reset, now):
    epoch = _epoch(reset)
    return _pct(remaining) if reset in (None, '') or (epoch is not None and epoch > now) else None


def _billing_blocked(data):
    if not isinstance(data, dict):
        return False
    if data.get('account_balances') or any(data.get(key) is True for key in ('overage_enabled', 'pay_per_use', 'credit_mode', 'metered', 'isUsingOverage', 'overageAllowed', 'isOverageAllowed')):
        return True
    if str(data.get('overageStatus', '')).casefold() in {'allowed', 'enabled', 'allowed_warning'}:
        return True
    extra = data.get('extra_usage')
    if extra is True or (isinstance(extra, dict) and (extra.get('is_enabled') is True or extra.get('enabled') is True)):
        return True
    fields = ' '.join(str(data.get(key) or '') for key in ('plan', 'billing_mode', 'billing_type'))
    return bool(re.search(r'\b(?:api(?:[ _-]key)?|pay[ _-]*(?:per[ _-]*use|as[ _-]*you[ _-]*go)|metered|credit(?:s)?|overage|usage[ _-]*based)\b', fields, re.I))


def _status(source, age, windows, max_age, billed=False):
    observed = age is not None and age <= max_age and windows and all(x is not None for x in windows)
    remaining = min(windows) if observed else None
    level = ('off' if billed else 'unknown' if remaining is None else 'free' if remaining > 50 else
             'essential' if remaining >= 20 else 'off')
    return {'source': source, 'age_seconds': round(age, 2) if age is not None else None,
            'remaining_percent': remaining, 'level': level, 'window_count': len(windows),
            'billing_blocked': billed}


def normalize(cached, agy: str, claude, *, now: float, max_age: float = MAX_AGE_SECONDS):
    """Parse source data without retaining account details or arbitrary labels."""
    cache = cached if isinstance(cached, dict) else {}
    age = _age(cache.get('age_s'))
    if age is None:
        stamp = _epoch(cache.get('fetched_at'))
        age = _age(now - stamp) if stamp is not None else None
    providers = cache.get('providers')
    providers = providers if isinstance(providers, dict) else {}
    output = {}
    for name, key in (('codex', 'openai-codex'), ('opencode', 'opencode-go')):
        data = providers.get(key)
        windows = []
        if isinstance(data, dict) and isinstance(data.get('windows'), list) and not data.get('unavailable_reason') and not data.get('stale') and not cache.get('stale'):
            for item in data['windows']:
                if isinstance(item, dict):
                    used = _pct(item.get('used_percent'))
                    windows.append(_window(100 - used, item.get('reset_at'), now) if used is not None else None)
                else:
                    windows.append(None)
        output[name] = _status('hermes_cached', age, windows, max_age, _billing_blocked(data))
    windows = []
    for line in agy.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) == 4 and parts[0].strip() and parts[1].strip() and re.fullmatch(r'\d+(?:\.\d+)?%', parts[2].strip()):
            windows.append(_window(float(parts[2].strip()[:-1]), parts[3].strip(), now))
        else:
            windows.append(None)
    agy_billed = any(_billing_blocked({'billing_mode': line.split('\t', 1)[0]}) for line in agy.splitlines())
    output['agy'] = _status('agy_usage', 0.0 if windows else None, windows, max_age, agy_billed)

    if isinstance(claude, dict) and 'observed_at' in claude:
        stamp = _epoch(claude['observed_at'])
        age = _age(now - stamp) if stamp is not None else None
        windows = [_window(window['remaining'], window['resets'], now) if isinstance(window, dict) and
                   {'remaining', 'resets'} <= set(window) else None for window in (claude.get('windows') or [])]
        output['claude'] = _status('claude_probe', age, windows, CLAUDE_PROBE_INTERVAL, claude.get('billing_blocked') is True)
        return output
    if isinstance(claude, dict) and 'at' in claude:
        entries = [claude]
    elif isinstance(claude, dict):
        entries = list(claude.values())
    else:
        entries = claude if isinstance(claude, list) else []
    entries = [(stamp, x) for x in entries if isinstance(x, dict) and (stamp := _epoch(x.get('at'))) is not None]
    windows = []
    claude_age = None
    if entries:
        stamp, entry = max(entries, key=lambda x: x[0])
        claude_age = _age(now - stamp)
        data = entry.get('payload')
        if isinstance(data, dict):
            for key in ('five_hour', 'seven_day'):
                item = data.get(key)
                used = _pct(item.get('utilization')) if isinstance(item, dict) else None
                windows.append(_window(100 - used, item.get('resets_at'), now) if used is not None else None)
    blocked = bool(entries) and claude_age is not None and claude_age <= max_age and _billing_blocked(data)
    output['claude'] = _status('claude_cache', claude_age, windows, max_age, blocked)
    return output


def _claude_event(text, now):
    events = [e.get('rate_limit_info') for e in _events(text) if e.get('type') == 'rate_limit_event']
    blocked = any(_billing_blocked(info) for info in events)
    windows = []
    for info in events:
        data = info.get('unifiedWindows') if isinstance(info, dict) else None
        if not isinstance(data, dict):
            continue
        windows = []
        for key in ('five_hour', 'seven_day'):
            item = data.get(key)
            used = item.get('utilization') if isinstance(item, dict) else None
            reset = _epoch(item.get('resetsAt')) if isinstance(item, dict) else None
            if _pct(used) is None or used > 1 or reset is None or reset <= now:
                windows.append(None)
            else:
                windows.append({'remaining': round((1 - used) * 100, 8), 'resets': reset})
    return {'observed_at': now, 'windows': windows, 'billing_blocked': blocked,
            'unknown': not blocked and (len(windows) != 2 or any(x is None for x in windows))}


def read_quota(*, hermes: Path | None = None, home: Path | None = None,
               timeout: float = 12, deadline: float | None = None, providers=()):
    hermes = Path(hermes if hermes is not None else hermes_home())
    home = Path(home if home is not None else data_home())

    def cached_file(name, limit):
        try:
            return read_json(hermes / name, max_bytes=limit)
        except (OSError, ValueError, RecursionError):
            return {}

    # Read the same file as `hermes quota status --json --cached` without
    # booting Hermes: this version's CLI startup writes logs and bytecode.
    cached = cached_file('quota_cache.json', 2 << 20)
    now = time.time()
    # Preserve the login environment needed by the official CLIs, never API
    # keys, custom endpoints, or checkout/project configuration.
    env = {k: v for k, v in os.environ.items() if k in {'HOME', 'PATH', 'LANG', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'TMPDIR'}}

    def available_time():
        left = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        return left if left > 0 and not os.path.lexists(home / 'PAUSE') else None

    def run(argv, left):
        return capture(argv, timeout=left, max_output=256 << 10, cwd=Path('/'), env=env)

    probe_path = home / 'claude-quota.json'

    def read_probe():
        try:
            value = read_json(probe_path, max_bytes=8192)
            return value if isinstance(value, dict) else {'unknown': True}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            return {'unknown': True}

    claude = read_probe()
    if 'claude' in providers and available_time() is not None:
        try:
            with locked(home, 'claude-quota.lock'):
                claude = read_probe()
                previous = _epoch(claude.get('observed_at'))
                left = available_time()
                if left is not None and not claude.get('unknown') and (previous is None or now - previous >= CLAUDE_PROBE_INTERVAL):
                    # Write ahead: a crashed/failed or unknown probe is not
                    # repeated automatically. Operator reset is explicit.
                    atomic_json(probe_path, {'observed_at': now, 'unknown': True})
                    result = run(claude_command('haiku', 'Reply only OK'), left)
                    output = result.stdout if not result.error_class else ''
                    claude = _claude_event(output, now)
                    if result.returncode != 0 and not claude['billing_blocked']:
                        claude = _claude_event('', now)
                    atomic_json(probe_path, claude)
        except (BlockingIOError, OSError, ValueError):
            claude = read_probe()
    left = available_time()
    agy = run(['agy', 'usage'], left) if 'agy' in providers and left is not None else None
    agy_text = agy.stdout if agy is not None and agy.returncode == 0 and not agy.error_class else ''
    return normalize(cached, agy_text, claude, now=time.time())


def permits(status, *, optional=True):
    return isinstance(status, dict) and (status.get('level') == 'free' or
                                          (not optional and status.get('level') == 'essential'))
