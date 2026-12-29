"""Fail-closed outbound privacy checks. Treat every finding as blocking."""

import argparse
import base64
import binascii
import hashlib
import html
import ipaddress
import json
import os
import quopri
import re
import stat
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from ._private import data_home
from .executors import capture
from ._secrets import KEY_HEADER, credential, external

MAX_TEXT = 4 << 20
MAX_TREE_BYTES = 32 << 20
MAX_FILES = 6000


class Hit(NamedTuple):
    rule: str
    location: str


def _fold(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text.casefold())
                   if unicodedata.category(c) not in {'Mn', 'Me', 'Cf'})


def _compact(text):
    return ''.join(c for c in text if c.isalnum())


class _Needles:
    """Aho–Corasick matcher; private list size cannot multiply scan time."""
    def __init__(self, patterns):
        self.edges, self.fail, self.end = [{}], [0], [False]
        for pattern in patterns:
            node = 0
            for char in pattern:
                if char not in self.edges[node]:
                    self.edges[node][char] = len(self.edges)
                    self.edges.append({})
                    self.fail.append(0)
                    self.end.append(False)
                node = self.edges[node][char]
            self.end[node] = True
        queue = deque(self.edges[0].values())
        while queue:
            node = queue.popleft()
            for char, nxt in self.edges[node].items():
                back = self.fail[node]
                while back and char not in self.edges[back]:
                    back = self.fail[back]
                self.fail[nxt] = self.edges[back].get(char, 0)
                self.end[nxt] |= self.end[self.fail[nxt]]
                queue.append(nxt)

    def matches(self, text):
        node = 0
        for char in text:
            while node and char not in self.edges[node]:
                node = self.fail[node]
            node = self.edges[node].get(char, 0)
            if self.end[node]:
                return True
        return False


def _variants(text):
    raw = _fold(text)
    visible = re.sub(r'[^\S\r\n]+', ' ', raw)
    visible = re.sub(r' ?(?:\[ ?at ?\]|\( ?at ?\)) ?| (?:at|arroba) (?=[a-z0-9_-]+(?:\.[a-z0-9_-]| (?:\[ ?dot ?\]|\( ?dot ?\)|dot |ponto )))', '@', visible)
    visible = re.sub(r' ?(?:\[ ?dot ?\]|\( ?dot ?\)) ?| (?:dot|ponto) ', '.', visible)
    punct = re.sub(r' ?([/@\\:_-]) ?', r'\1', visible)
    punct = re.sub(r'(?<=\d) ?\. ?(?=\d)', '.', punct)
    punct = re.sub(r' ?\. ?ts ?\. ?net\b', '.ts.net', punct)
    return tuple(dict.fromkeys((raw, visible, punct)))


RULES = {
    'home_path': re.compile(r'/(?:home|users|root)(?:/|(?=\s|$))|[a-z]:\\users\\|~[/\\][\w.-]+[/\\][\w.]|\$\{?home\}?[/\\][\w.]|/(?:run/media|mnt|media|volumes)/[\w.]|/data/[\w.-]+/[\w.]|(?<!\w)-home-[a-z0-9]+-[a-z0-9]'),
    'email': re.compile(r"(?<![\w.!#$%&'*+/=?^`{|}~-])[\w.!#$%&'*+/=?^`{|}~-]+@[a-z0-9_][a-z0-9_-]*(?:\.[a-z0-9_][a-z0-9_-]*)+"),
    'email_local': re.compile(r'(?<![\w.+/-])[\w.+-]+@[a-z][a-z0-9-]{2,62}(?:\.\(none\))?(?![\w./-])'),
    'phone': re.compile(r'(?<![\w.])(?:\+\s?\d{1,3}[ .-]{0,3})?(?:\(\d{2,4}\)\s?|\d{2,4}[ .-])?\d{3,5}[ .-]\d{4}(?!\d)|(?<![\w.])\+[1-9]\d{9,14}(?![\w.])|\b(?:phone|tel|telefone)\s*[:=]\s*[1-9]\d{9,14}\b|(?<![\w.])\d{2}(?:[ .]\d{2}){4,6}(?:\.\d)?(?![\w.])'),
    'cpf': re.compile(r'(?<![\w.])\d{3}\.\d{3}\.\d{3}-\d{2}(?![\w.])|\bcpf\s*+[:=]?\s*+\d{11}\b'),
    'key': KEY_HEADER,
    'tailnet_host': re.compile(r'(?<![\w.-])[a-z0-9-]{1,63}\.(?:ts\.net|local)\b'),
    'session_id': re.compile(r'(?<!\w)20\d{6}[\s_-]{1,4}\d{6}[\s_-]{1,4}[0-9a-f]{6,32}\b|\b(?:hermes[ _-]?)?session[ _-]?id[=:][\s\'\"]{0,4}[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\b'),
    'personal_id': re.compile(r'\b(?:\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}|(?:cep\s*+[:=]?\s*+|(?:rua|street)\b.{0,70})\d{5}-\d{3}|(?:rg\s*+[:=]?\s*+)?\d{2}\.\d{3}\.\d{3}-[\dx])\b'),
    'plate': re.compile(r'\b(?:plate|placa)\s*+[:=]?\s*+[a-z]{3}-?\d[a-z\d]\d{2}\b|\b(?-i:[A-Z]{3}[0-9][A-Z][0-9]{2})\b'),
    'birth_date': re.compile(r'\b(?:born|birth(?: date)?|dob|nascimento)\s*+[:=]?\s*+(?:(?:19|20)\d{2}[-/]\d{2}[-/]\d{2}|\d{1,2}[/.-]\d{1,2}[/.-](?:19|20)\d{2})\b'),
    'mac': re.compile(r'(?<![\w:])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![\w:])'),
    'embedded_data': re.compile(r'data:(?:image|audio|video|application)/[^\s;]{1,64};base64,|[\'\"]image/[^\s\'\"]{1,48}[\'\"]\s*:\s*[\[\'\"]', re.I),
}
IP_CANDIDATES = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])|(?<![\w:])[0-9a-f]{0,4}:[0-9a-f:]{1,44}(?![\w:])')
ESCAPE = re.compile(r'\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{2})|([0-7]{3}))')
MD_ESCAPE = re.compile(r'\\([!-/:-@\[-`{-~])')
ARMOR = re.compile(r'[A-Za-z0-9+/_=-]{8,}')
ARMOR_LINES = re.compile(r'(?m)^(?:[A-Za-z0-9+/]{64,76}\r?\n)+[A-Za-z0-9+/]{4,76}={0,4}(?=\r?$)')
BASE32 = re.compile(r'[A-Z2-7]{8,}')
QP = re.compile(r'=(?:[a-fA-F0-9]{2}|\r?\n)')
UTF_SEVEN = re.compile(r'\+[A-Za-z0-9+/]{2,64}-')
DIFF_PREFIX = re.compile(r'\n[+\-] ?')
DIFF_PAD = re.compile(r'(?m)^\+([^\n]{1,256}) [a-zA-Z0-9]\n(?=\+)')
MARKUP = re.compile(r'<!--(?:(?!<!--|-->).)*-->', re.S)
WORDS = dict(zip(('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine'), '0123456789'))
WORDS.update(zip(('zero', 'um', 'dois', 'tres', 'quatro', 'cinco', 'seis', 'sete', 'oito', 'nove'), '0123456789'))
WORD_DIGITS = '|'.join(WORDS)
WORD_RUN = re.compile(r'(?<!\w)(?:(?:' + WORD_DIGITS + r') ){5,14}(?:' + WORD_DIGITS + r')(?!\w)')
DOC_NETS = tuple(map(ipaddress.ip_network, ('192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', '2001:db8::/32')))
EXAMPLE_DOMAINS = {'example.com', 'example.net', 'example.org'}


def _ip_match(text):
    for value in IP_CANDIDATES.finditer(text):
        try:
            address = ipaddress.ip_address(value.group())
            if address.is_unspecified or address.is_loopback or any(address in net for net in DOC_NETS):
                continue
            start, end = value.span()
            if (address.version == 6 and start >= 2 and text[start-1:start] == '[' and
                    text[start-2].isalnum() and text[end:end+1] == ']'):
                continue  # unquoted source subscript, not a standalone address
        except ValueError:
            continue
        return True
    return False


def read_regular_bytes(path, bound=MAX_TEXT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError('unsupported file')
        raw = f.read(bound + 1)
    if len(raw) > bound or b'\0' in raw:
        raise ValueError('oversize or binary file')
    return raw


def _read_regular(path, bound=MAX_TEXT):
    return read_regular_bytes(path, bound).decode('utf-8')


def _decoded(text):
    def char(match):
        found = next(x for x in match.groups() if x is not None)
        n = int(found, 8 if match[5] is not None else 16)
        return chr(n) if 0x20 <= n <= 0x10ffff and n != 0xfffd and not 0xd800 <= n <= 0xdfff else match[0]

    def utf7(match):
        try:
            return match[0].encode().decode('utf-7')
        except UnicodeError:
            return match[0]

    yield MD_ESCAPE.sub(r'\1', text)
    decoded = UTF_SEVEN.sub(utf7, unquote(html.unescape(ESCAPE.sub(char, text)), errors='replace'))
    yield MD_ESCAPE.sub(r'\1', decoded.replace('\ufffd', ' ').replace('\0', ' '))
    if QP.search(text):
        decoded = quopri.decodestring(text.encode()).decode('utf-8', 'replace')
        yield MD_ESCAPE.sub(r'\1', decoded.replace('\ufffd', ' ').replace('\0', ' '))


def _armor_tokens(text):
    for match in ARMOR.finditer(text):
        yield match[0]
    for match in ARMOR_LINES.finditer(text):
        yield ''.join(match[0].splitlines())


def _armored(text):
    for raw in _armor_tokens(text):
        # Padding may be malformed or attached to assignment syntax. Bare
        # hexadecimal digests and identifier-shaped tokens are not binary proof.
        for token in raw.split('='):
            if len(token) < 8 or token[0] in '-_/' and len(set(token)) < 3:
                continue
            blobs = []
            if len(token) % 2 == 0 and re.fullmatch(r'[a-fA-F0-9]+', token):
                blobs.append(bytes.fromhex(token))
            else:
                try:
                    blobs.append(base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True))
                except (ValueError, binascii.Error):
                    pass
            if BASE32.fullmatch(token):
                try:
                    blobs.append(base64.b32decode(token + '=' * (-len(token) % 8)))
                except (ValueError, binascii.Error):
                    pass
            for blob in blobs:
                if blob.startswith((b'PK' + bytes((3, 4)), b'openssh-key-v1' + bytes(1), b'\x1f\x8b', b'\x89PNG')) or (
                    len(blob) >= 12 and blob[0] == 0x78 and blob[1] in {0x01, 0x5e, 0x9c, 0xda}
                ):
                    yield None
                    continue
                try:
                    decoded = blob.decode('utf-8')
                except UnicodeError:
                    continue
                if decoded and all(c.isprintable() or c in '\t\r\n' for c in decoded):
                    yield decoded


def _rule(name, expr, text):
    if name == 'email':
        return any(match[0].rsplit('@', 1)[1] not in EXAMPLE_DOMAINS for match in expr.finditer(text))
    return expr.search(text) is not None


def _scan(text, location, needles, *, external_scan=False, armor=True, decode=True):
    if not isinstance(text, str) or '\x00' in text or '\ufffd' in text or re.search(r'[\ud800-\udfff]', text) or len(text.encode()) > MAX_TEXT:
        return [Hit('unscannable', location)]
    hits = []
    for line_no, line in enumerate(text.split('\n'), 1):
        if not line.strip():
            continue
        variants = _variants(line)
        at = f'{location}:{line_no}'
        if any(needles[0].matches(value) or needles[1].matches(_compact(value)) for value in variants):
            hits.append(Hit('denylist', at))
        for name, expr in RULES.items():
            inputs = (*variants, line) if name == 'plate' else variants
            if any(_rule(name, expr, value) for value in inputs):
                hits.append(Hit(name, at))
        if any(_ip_match(value) for value in variants):
            hits.append(Hit('ip_address', at))
        if any(credential(value) for value in variants):
            hits.append(Hit('token', at))
    # Full-field checks preserve token boundaries; apply each transform once.
    candidates = tuple(dict.fromkeys((text, *(_decoded(text) if decode else ()))))
    decoded_armor = []
    for candidate in candidates:
        if candidate != text:
            hits.extend(_scan(candidate, location, needles, armor=False, decode=False))
        if armor:
            for decoded in _armored(candidate):
                if decoded is None:
                    hits.append(Hit('armored_data', location))
                else:
                    decoded_armor.append(decoded)
        raw = _fold(DIFF_PREFIX.sub('\n', MARKUP.sub('', candidate)))
        if needles[0].matches(raw) or needles[1].matches(_compact(raw)):
            if not any(hit.rule == 'denylist' for hit in hits):
                hits.append(Hit('denylist', location))
        elif needles[1].matches(_compact(_fold(DIFF_PAD.sub(r'\1\n', candidate)))):
            hits.append(Hit('denylist', location))
        for name, expr in RULES.items():
            # Do not collapse all adjacent lines into a single document.
            joined = re.sub(r'(?<=[@-])[ \t]*\r?\n[ \t]*|\r?\n[ \t]*(?=@)', '', raw) if name in {'email', 'phone'} else raw
            if name == 'phone':
                joined = re.sub(r'(?<=[\d)])[ \t]*\r?\n[ \t]*(?=\d)', ' ', joined)
            if _rule(name, expr, joined) and not any(hit.rule == name for hit in hits):
                hits.append(Hit(name, location))
        flat = re.sub(r'\s+', ' ', raw)
        if credential(flat) and not any(hit.rule == 'token' for hit in hits):
            hits.append(Hit('token', location))
        if any(len(digits) >= 10 or needles[1].matches(digits) for m in WORD_RUN.finditer(flat)
               if (digits := ''.join(WORDS[word] for word in m[0].split()))):
            hits.append(Hit('phone_words', location))
        if any(('LATIN' in scripts and len(scripts) > 1) for scripts in (
            {unicodedata.name(c, '').split(' ', 1)[0] for c in token if c.isalpha()}
            & {'LATIN', 'GREEK', 'CYRILLIC'} for token in re.findall(r'[^\W\d_]+', raw)
        )):
            hits.append(Hit('mixed_script', location))
    if decoded_armor:
        for item in decoded_armor:
            hits.extend(_scan(item, location, needles, armor=False))
    if external_scan and not hits and text.strip():
        if rule := external('\n'.join((*candidates, *decoded_armor)).encode()):
            hits.append(Hit(rule, location))
    return hits


def git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_GRAFT_FILE='/dev/null',
               GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    return env


def _git(repo, *args, binary=False):
    return capture(['git', '--no-replace-objects', '--no-optional-locks', '-c', 'core.commitGraph=false',
                    '-C', str(repo), *args], timeout=8, max_output=MAX_TEXT+1, env=git_env(), binary=binary)


def _ident(home):
    try:
        configured = json.loads(_read_regular(home / 'public-identity.json', 4096))
        name, mail = configured['name'], configured['email']
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    if not all(isinstance(x, str) and x for x in (name, mail)) or any(s in name + mail for s in '<>\n\r'):
        return None
    return f'{name} <{mail}>'


def _metadata(text, identity, needles, location, external_scan):
    header, separator, body = text.partition('\n\n')
    clean = []
    hits = []
    for line in header.split('\n'):
        if line.startswith(('author ', 'committer ')):
            match = re.fullmatch(r'(?:author|committer) ([^<>]+ <[^<>]+>) ([0-9]{1,10}) [+-](?:[01][0-9]|2[0-3])[0-5][0-9]', line)
            if not match or match[1] != identity:
                hits.append(Hit('unexpected_identity', location))
            elif (needles[0].matches(_fold(identity)) or needles[1].matches(_compact(_fold(identity))) or
                  any(matcher.matches(match[2]) for matcher in needles)):
                hits.append(Hit('denylist', location))
            # Exempt only the exact configured identity and structural timestamp,
            # never commit messages or any other metadata.
            continue
        clean.append(line)
    return hits + _scan('\n'.join(clean) + separator + body, location, needles, external_scan=external_scan)


def _tree(roots, needles, repo, external_scan):
    pending = list(reversed(roots))
    explicit = set(roots)
    budget, count = MAX_TREE_BYTES, 0
    while pending:
        path = pending.pop()
        count += 1
        where = f'tree[{count}]'
        if count > MAX_FILES or budget < 0:
            yield Hit('tree_limit', 'tree')
            return
        try:
            # Fail closed when any component of an explicitly supplied path is a symlink.
            if path.absolute() != path.resolve(strict=True):
                yield Hit('unsafe_file', where)
                continue
            if path in explicit:
                base = Path(repo).resolve() if repo is not None else None
                absolute = path.absolute()
                parts = absolute.relative_to(base).parts if base and absolute.is_relative_to(base) else path.parts
                for part in parts:
                    yield from _scan(part, where + ':name', needles, external_scan=external_scan)
            else:
                yield from _scan(path.name, where + ':name', needles, external_scan=external_scan)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                if path.name != '.git':
                    pending.extend(reversed(sorted((p for p in path.iterdir() if p.name != '.git'))))
            elif stat.S_ISREG(info.st_mode):
                data = _read_regular(path, min(MAX_TEXT, budget))
                budget -= info.st_size
                yield from _scan(data, where + ':content', needles, external_scan=external_scan)
            else:
                yield Hit('unsafe_file', where)
        except (OSError, UnicodeError, ValueError, RuntimeError):
            yield Hit('unsafe_file', where)


def _changed(repo, changes, label, needles, external_scan, *, preimages=False):
    if changes.returncode or changes.error_class or '\ufffd' in changes.stdout:
        yield Hit('git_unavailable', label)
        return
    items = changes.stdout.split('\0')
    if items[-1] or len(items) % 2 != 1 or len(items) > MAX_FILES * 2 + 1:
        yield Hit('git_unavailable', label)
        return
    budget = MAX_TREE_BYTES
    seen = set()
    for i in range(0, len(items) - 1, 2):
        record, path = items[i:i + 2]
        location = f'{label}[{i // 2 + 1}]'
        yield from _scan(path, location + ':name', needles, external_scan=external_scan)
        fields = record.split()
        if len(fields) != 5:
            yield Hit('git_unavailable', location)
            continue
        images = [(fields[1], fields[3])]
        if preimages:
            images.append((fields[0].removeprefix(':'), fields[2]))
        for mode, object_id in images:
            if mode == '000000':
                continue
            if mode not in {'100644', '100755'} or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', object_id):
                yield Hit('unsafe_file', location)
                continue
            if object_id in seen:
                continue
            seen.add(object_id)
            blob = _git(repo, 'cat-file', 'blob', object_id)
            budget -= len(blob.stdout.encode('utf-8'))
            if budget < 0:
                yield Hit('tree_limit', label)
                return
            if blob.returncode or blob.error_class:
                yield Hit('unscannable', location)
            else:
                yield from _scan(blob.stdout, location + ':content', needles, external_scan=external_scan)


def _staged(repo, needles, external_scan):
    if repo is None:
        yield Hit('git_unavailable', 'index')
        return
    args = ('diff', '--cached', '--raw', '-z', '--no-ext-diff', '--no-textconv', '--no-renames', '--no-abbrev', '--')
    changes = _git(repo, *args)
    yield from _changed(repo, changes, 'index', needles, external_scan, preimages=True)
    current = _git(repo, *args)
    if current.returncode or current.error_class or current.stdout != changes.stdout:
        yield Hit('index_changed', 'index')


def check(text: str | None = None, *, home: Path | None = None, files=None, repo: Path | None = None,
          staged: bool = False, commit_metadata: str | None = None, commits=(),
          payloads=(), external_scan=False) -> list[Hit]:
    """Return only blocking rule/location pairs; an empty result means pass.

    Locations are structural ordinals, not potentially private filenames.
    Supply every outbound surface to this gate; do not publish on a hit.
    """
    root = Path(home if home is not None else data_home())
    try:
        denylist = _read_regular(root / 'denylist.txt', 256 << 10)
    except (OSError, UnicodeError, ValueError):
        return [Hit('denylist_unavailable', 'denylist')]
    patterns = [fold for line in denylist.splitlines() if line.strip() and not line.lstrip().startswith('#') and (fold := _fold(line.strip()))]
    if not patterns:
        return [Hit('denylist_empty', 'denylist')]
    if len(patterns) > 5000:
        return [Hit('denylist_limit', 'denylist')]
    needles = (_Needles(patterns), _Needles(flat for pattern in patterns if len(flat := _compact(pattern)) >= 3))
    hits = []
    if text is not None:
        hits.extend(_scan(text, 'text', needles, external_scan=external_scan))
    if files is not None:
        roots = [Path(files)] if isinstance(files, (str, os.PathLike)) else [Path(p) for p in files]
        hits.extend(_tree(roots, needles, repo, external_scan))
    for i, (name, raw) in enumerate(payloads, 1):
        location = f'payload[{i}]'
        hits.extend(_scan(name, location + ':name', needles, external_scan=external_scan))
        try:
            content = raw.decode('utf-8')
        except UnicodeError:
            hits.append(Hit('unscannable', location))
        else:
            hits.extend(_scan(content, location + ':content', needles, external_scan=external_scan))
    if staged:
        hits.extend(_staged(repo, needles, external_scan))
    identity = _ident(root) if commit_metadata is not None or commits else None
    if commit_metadata is not None:
        hits.extend(_metadata(commit_metadata, identity, needles, 'commit_metadata', external_scan))
    for i, ref in enumerate(commits, 1):
        location = f'commit[{i}]'
        if repo is None or not isinstance(ref, str) or not ref or len(ref) > 256 or ref.startswith('-'):
            hits.append(Hit('git_unavailable', location))
            continue
        resolved = _git(repo, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}')
        oid = resolved.stdout.strip()
        if resolved.returncode or resolved.error_class or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', oid):
            hits.append(Hit('git_unavailable', location))
            continue
        result = _git(repo, 'cat-file', 'commit', oid)
        if result.returncode or result.error_class:
            hits.append(Hit('git_unavailable', location))
        else:
            hits.extend(_metadata(result.stdout, identity, needles, location, external_scan))
            raw = _git(repo, 'diff-tree', '--root', '-m', '-r', '--raw', '-z', '--no-commit-id', '--no-renames',
                       '--no-abbrev', '--no-ext-diff', '--no-textconv', oid, '--')
            hits.extend(_changed(repo, raw, location, needles, external_scan))
    return list(dict.fromkeys(hits))


def issue_digest(title, body):
    if not all(isinstance(value, str) and len(value) <= MAX_TEXT for value in (title, body)):
        return None
    return hashlib.sha256(json.dumps([title, body], ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def read_issue_events(fetch_page):
    """Read a trusted API paginator: each page returns (events, next cursor).

    Exhaustion is required. Errors, loops and excessive histories fail closed.
    """
    cursor, seen, events = None, set(), []
    for _ in range(100):
        if cursor in seen:
            raise ValueError('repeated event cursor')
        seen.add(cursor)
        batch, cursor = fetch_page(cursor)
        if not isinstance(batch, (list, tuple)) or len(batch) > 100 or (cursor is not None and not isinstance(cursor, str)):
            raise ValueError('invalid event page')
        events.extend(batch)
        if cursor is None:
            return tuple(events)
    raise ValueError('timeline limit')


def _event_time(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


_UNKNOWN_EDIT = object()


def issue_may_start(author: str, owner: str, labels, label_events=(), *, title=None, body=None,
                    approved_digest=None, edited_at=_UNKNOWN_EDIT, fetch_page=None,
                    issue_id=None, host_record=None) -> bool:
    """Accept trusted API login/label objects and a complete chronological timeline.

    Never infer approval from a body, comment, label text alone or actor name.
    An unlabel event clears approval; a different actor's add does not grant it.
    `edited_at` must come from a trusted snapshot and cover both title and
    body; None means the API positively reported no edits. Use its current
    content digest, not an inferred more recent revision, for work dispatch.
    Comments are never authorized. A host record binds a canonical issue ID
    and digest and must come from the host's private approval store.
    """
    login = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?')
    if not isinstance(owner, str) or not login.fullmatch(owner) or not isinstance(author, str) or not login.fullmatch(author.removesuffix('[bot]')):
        return False
    digest = issue_digest(title, body)
    if digest is None:
        return False
    if isinstance(issue_id, str) and issue_id and host_record == (issue_id, digest):
        return True
    if fetch_page is None or label_events or not any((label.get('name') if isinstance(label, dict) else label) == 'approved' for label in (labels or ())):
        return False
    try:
        events = read_issue_events(fetch_page)
    except Exception:
        return False
    stamp = _event_time(edited_at) if edited_at is not None else None
    if edited_at is not None and stamp is None:
        return False
    approved = None
    for event in events:
        if isinstance(event, dict) and event.get('event') in {'renamed', 'edited'}:
            change = _event_time(event.get('created_at'))
            if change is None:
                return False
            stamp = max(stamp, change) if stamp is not None else change
        if not isinstance(event, dict) or not isinstance(event.get('label'), dict) or event['label'].get('name') != 'approved':
            continue
        actor = event.get('actor')
        if event.get('event') == 'unlabeled':
            approved = None
        elif event.get('event') == 'labeled':
            approved = (_event_time(event.get('created_at')) if isinstance(actor, dict) and
                        isinstance(actor.get('login'), str) and actor['login'].casefold() == owner.casefold() else None)
    return approved is not None and (stamp is None or stamp < approved) and digest == approved_digest


def _release_paths(repo):
    listed = _git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--deduplicate')
    if listed.returncode or listed.error_class or '\ufffd' in listed.stdout or not listed.stdout.endswith('\0'):
        raise ValueError('could not list publishable paths')
    return [Path(repo) / p for p in listed.stdout.split('\0') if p]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--staged', action='store_true')
    parser.add_argument('--tree', action='store_true', help='Scan tracked and non-ignored working files')
    parser.add_argument('--generic', action='store_true', help='CI-only file scan without private policy; does not authorize publication')
    parser.add_argument('--commit', action='append', default=[])
    parser.add_argument('files', nargs='*', type=Path)
    args = parser.parse_args(argv)
    if not (args.files or args.staged or args.commit or args.tree):
        parser.error('specify --tree, --staged, --commit, or files')
    if args.generic and (args.staged or args.commit):
        parser.error('generic CI mode checks working files only')
    try:
        files = [*args.files, *(_release_paths(args.repo) if args.tree else [])]
        if args.generic:
            empty = (_Needles(()), _Needles(()))
            hits = list(_tree(files, empty, args.repo, True))
        else:
            hits = check(files=files, repo=args.repo, staged=args.staged, commits=args.commit, external_scan=True)
    except (OSError, UnicodeError, ValueError):
        hits = [Hit('unscannable', 'release')]
    for hit in hits:
        print(hit.rule, hit.location)
    return int(bool(hits))


if __name__ == '__main__':
    raise SystemExit(main())
