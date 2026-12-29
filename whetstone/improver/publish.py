"""Host-only publication: proposals contain text, never a Git repository."""

import os
import re
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

from ._private import data_home
from .executors import _clean_checkout, capture, sandbox_argv
from .privacy import MAX_FILES, MAX_TEXT, MAX_TREE_BYTES, _ident, check, git_env

OID = re.compile(r'[a-f0-9]{40}|[a-f0-9]{64}')
PROTECTED = frozenset(('whetstone/improver', 'whetstone/home.py', 'whetstone/__init__.py', 'whetstone/__main__.py', 'tests', 'bench',
                       '.github', '.gitlab', '.gitlab-ci.yml', '.circleci', '.buildkite', '.ci', 'ci',
                       'workflows', '.azure', 'azure-pipelines.yml', 'jenkinsfile', 'pyproject.toml',
                       'docs/spec.md', 'setup.py', 'setup.cfg', 'tox.ini', 'pytest.ini', 'noxfile.py'))


@dataclass(frozen=True)
class Publication:
    """Untrusted data. `files` are relative path/text pairs, not attachments on disk."""
    kind: str
    title: str = ''
    body: str = ''
    files: tuple[tuple[str, str], ...] = ()
    deletions: tuple[str, ...] = ()
    message: str = ''


@dataclass(frozen=True)
class Destination:
    """Owner-supplied, never accepted from a proposal. PRs use a new head ref."""
    remote: str
    base_ref: str = ''
    base: str = ''
    head_ref: str = ''


@dataclass(frozen=True)
class Outbound:
    destination: Destination
    kind: str
    title: str
    body: str
    files: tuple[tuple[str, bytes], ...]
    deletions: tuple[str, ...]
    message: str
    tip: str | None = None


def _fail(status, **kwargs):
    return {'published': False, 'status': status, **kwargs}


def _matches(path):
    name = path.casefold()
    parts = name.split('/')
    return (any(name == prefix or name.startswith(prefix + '/') or prefix.startswith(name + '/') for prefix in PROTECTED)
            or any(p in {'tests', 'test', '.github', '.git', '.gitmodules', '.gitattributes', '.gitignore'} for p in parts)
            or parts[-1].startswith(('conftest.', 'test_')) or parts[-1].endswith('_test.py'))


def _path(path):
    if (type(path) is not str or not 1 <= len(path.encode()) <= 1024 or '\\' in path or
            any(not part or part in {'.', '..'} or part.casefold() == '.git' or part.endswith(('.', ' '))
                for part in path.split('/')) or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise ValueError('invalid relative path')
    return path


def _text(value):
    if type(value) is not str or any((ord(c) < 32 and c not in '\t\r\n') or 127 <= ord(c) < 160 for c in value):
        raise ValueError('not UTF-8 text')
    raw = value.encode()
    if len(raw) > MAX_TEXT:
        raise ValueError('text limit')
    return raw


def _freeze(p, dest):
    if type(p) is not Publication or p.kind not in ('issue', 'pr', 'push'):
        raise ValueError('unsupported publication')
    if type(p.files) not in (list, tuple) or type(p.deletions) not in (list, tuple) or len(p.files) + len(p.deletions) > MAX_FILES:
        raise ValueError('change count')
    for text in (p.title, p.body, p.message):
        _text(text)
    budget = MAX_TREE_BYTES
    files = []
    for pair in p.files:
        if type(pair) not in (list, tuple) or len(pair) != 2:
            raise ValueError('expected path and text')
        path, text = _path(pair[0]), _text(pair[1])
        budget -= len(text)
        if budget < 0:
            raise ValueError('change size')
        files.append((path, text))
    deletions = tuple(_path(path) for path in p.deletions)
    paths = [path.casefold() for path, _ in files] + [path.casefold() for path in deletions]
    unique = set(paths)
    if len(unique) != len(paths) or any('/'.join(parts[:i]) in unique for name in paths
        for parts in [name.split('/')] for i in range(1, len(parts))):
        raise ValueError('duplicate or conflicting path')
    if p.kind == 'issue':
        if not p.title.strip() or p.message or deletions:
            raise ValueError('invalid issue')
    elif not p.message.strip() or not paths or (p.kind == 'pr' and not p.title.strip()):
        raise ValueError('empty proposal')
    message = p.message if not p.message or p.message.endswith('\n') else p.message + '\n'
    return Outbound(dest, p.kind, p.title, p.body, tuple(files), deletions, message)


def _run_git(repo, *args, stdin=b'', identity=None, timeout=25):
    env = git_env()
    if identity is not None:
        name, mail = identity.removesuffix('>').rsplit(' <', 1)
        env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=mail, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=mail)
    argv = ['/usr/bin/git', '--no-replace-objects', '-c', 'core.hooksPath=/dev/null', '-c', 'core.commitGraph=false',
            '-c', 'protocol.ext.allow=never', '-c', 'http.followRedirects=false', '-C', str(repo), *args]
    result = capture(argv, env=env, stdin=stdin, binary=True, timeout=timeout, max_output=MAX_TEXT+4096)
    if result.returncode != 0 or result.error_class:
        raise ValueError('host Git operation failed')
    return result.stdout


def _oid(raw):
    oid = raw.decode('ascii').strip()
    if not OID.fullmatch(oid):
        raise ValueError('invalid object id')
    return oid


def _remote_oid(repo, remote, ref):
    result = _run_git(repo, 'ls-remote', '--refs', '--', remote, ref)
    if not result:
        return None
    line = result.decode('ascii').splitlines()
    if len(line) != 1 or line[0].partition('\t')[2] != ref:
        raise ValueError('unexpected remote ref')
    return _oid(line[0].partition('\t')[0].encode())


def _test_tree(repo, obj, *, tree=False, timeout=120):
    deadline = time.monotonic() + timeout
    try:
        with tempfile.TemporaryDirectory(prefix='whetstone-verify-') as temp:
            checkout = Path(temp) / 'checkout'
            _clean_checkout(repo, checkout, deadline, **({'tree': obj} if tree else {'commit': obj}))
            script = ('import os, sys, unittest; os.chdir("/checkout"); '
                      'os.environ["WHETSTONE_NO_NESTED_SANDBOX"] = "1"; sys.path.insert(0, "/checkout"); '
                      'suite = unittest.defaultTestLoader.discover("/checkout/tests", top_level_dir="/checkout"); '
                      'result = unittest.TextTestRunner().run(suite); '
                      'sys.exit(not (result.testsRun > len(result.skipped) and result.wasSuccessful()))')
            argv = sandbox_argv(['/usr/bin/python3', '-I', '-S', '-B', '-c', script], checkout=checkout)
            result = capture(argv, timeout=deadline - time.monotonic(), max_output=256 << 10)
            return result.error_class is None and result.returncode == 0
    except (OSError, ValueError, TimeoutError):
        return False


def verify_commit(repo: Path, tip: str, *, timeout=120):
    return bool(isinstance(tip, str) and OID.fullmatch(tip) and _test_tree(repo, tip, timeout=timeout))


def _index(repo):
    existing = {}
    records = _run_git(repo, 'ls-files', '--stage', '-z').split(b'\0')
    if records.pop() or len(records) > MAX_FILES:
        raise ValueError('invalid index listing')
    for item in records:
        header, path = item.split(b'\t', 1)
        mode, oid, stage = header.split()
        if stage != b'0' or mode not in (b'100644', b'100755'):
            raise ValueError('unsupported base entry')
        existing[path.decode('utf-8')] = mode, oid
    return existing


def _stage(repo, base, proposal):
    _run_git(repo, 'read-tree', base)
    expected = _index(repo)
    entries = []
    for path in proposal.deletions:
        if path not in expected:
            raise ValueError('deletion is not a file')
        del expected[path]
        entries.append(b'0 ' + b'0' * len(base) + b'\t' + path.encode() + b'\0')
    for path, raw in proposal.files:
        oid = _oid(_run_git(repo, 'hash-object', '-w', '--no-filters', '--stdin', stdin=raw)).encode()
        mode = expected[path][0] if path in expected else b'100644'
        expected[path] = mode, oid
        entries.append(mode + b' ' + oid + b'\t' + path.encode() + b'\0')
    _run_git(repo, 'update-index', '-z', '--index-info', stdin=b''.join(entries))
    if _index(repo) != expected:
        raise ValueError('staging changed additional paths')
    return _oid(_run_git(repo, 'write-tree'))


def publish(publication: Publication, *, destination: Destination | None = None, home=None,
            transport=None, verify=None, authorize=None):
    """Authorize frozen data, then use a fresh host-only repository and one ref.

    The trusted authorizer checks destination-bound approvals for this exact
    frozen payload (including benchmark and review). The issue/PR adapter must
    send only this data and read back the exact target; no adapter ships here.
    """
    root = Path(home if home is not None else data_home())
    if os.path.lexists(root / 'PAUSE'):
        return _fail('paused')
    try:
        payload = _freeze(publication, destination)
    except (TypeError, ValueError, UnicodeError):
        return _fail('invalid_proposal')
    paths = (*payload.deletions, *(path for path, _ in payload.files))
    if any(_matches(path) for path in paths):
        return _fail('protected_change_refused', open_questions=['Can a human verify that the proposed changes only tighten the protected controls?'])
    if type(destination) is not Destination or not all(type(value) is str for value in (
        destination.remote, destination.head_ref, destination.base_ref, destination.base
    )) or not (
        destination.remote.startswith(('https://', 'ssh://')) or Path(destination.remote).is_absolute()
    ):
        return _fail('destination_required')
    ref = destination.head_ref or destination.base_ref
    attachments = (*payload.files, *((path, b'') for path in payload.deletions))
    if hits := check('\n'.join((ref, destination.base_ref, payload.title, payload.body, payload.message)),
                     home=root, payloads=attachments, external_scan=True):
        return _fail('privacy_blocked', hits=hits)
    try:
        if authorize is None or authorize(payload) is not True:
            return _fail('verification_missing')
        if payload.kind != 'push' and (transport is None or verify is None):
            return _fail('transport_or_readback_missing')
        if payload.kind != 'issue':
            base = destination.base
            if (not isinstance(base, str) or not OID.fullmatch(base) or
                    not all(r.startswith('refs/heads/') for r in (destination.base_ref, ref)) or
                    (payload.kind == 'pr') != (ref != destination.base_ref)):
                return _fail('invalid_destination')
            identity = _ident(root)
            if identity is None:
                return _fail('identity_required')
            parent = root.resolve(strict=True)
            with tempfile.TemporaryDirectory(prefix='publish-', dir=parent) as tmp:
                repo = Path(tmp)
                _run_git(repo, 'init', '-q', '--template=', '--object-format=' + ('sha1' if len(base) == 40 else 'sha256'))
                for branch in (destination.base_ref, ref):
                    _run_git(repo, 'check-ref-format', branch)
                if _remote_oid(repo, destination.remote, destination.base_ref) != base:
                    return _fail('remote_base_changed')
                _run_git(repo, 'fetch', '--no-tags', '--no-recurse-submodules', '--no-auto-gc', '--',
                         destination.remote, destination.base_ref)
                if _oid(_run_git(repo, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')) != base:
                    return _fail('remote_base_changed')
                tree = _stage(repo, base, payload)
                if tree == _oid(_run_git(repo, 'rev-parse', base + '^{tree}')):
                    return _fail('no_change')
                if not _test_tree(repo, tree, tree=True):
                    return _fail('host_tests_failed')
                message = payload.message.encode()
                tip = _oid(_run_git(repo, 'commit-tree', tree, '-p', base, '-F', '-', stdin=message, identity=identity))
                raw = _run_git(repo, 'cat-file', 'commit', tip)
                if raw.partition(b'\n\n')[2] != message:
                    return _fail('message_changed')
                if hits := check(home=root, commit_metadata=raw.decode(), external_scan=True):
                    return _fail('privacy_blocked', hits=hits)
                if os.path.lexists(root / 'PAUSE'):
                    return _fail('paused')
                if _remote_oid(repo, destination.remote, destination.base_ref) != base:
                    return _fail('remote_base_changed')
                lease = base if ref == destination.base_ref else ''
                _run_git(repo, 'push', '--no-follow-tags', '--recurse-submodules=no',
                         f'--force-with-lease={ref}:{lease}', '--', destination.remote, f'{tip}:{ref}')
                if _remote_oid(repo, destination.remote, ref) != tip:
                    return _fail('publication_unverified')
                payload = replace(payload, tip=tip)
                if payload.kind == 'push':
                    return {'published': True, 'status': 'published', 'tip': tip}
        if os.path.lexists(root / 'PAUSE'):
            return _fail('paused')
        result = transport(payload)
        if verify(payload, result) is True:
            return {'published': True, 'status': 'published', 'tip': payload.tip}
    except Exception:
        return _fail('publication_unverified')
    return _fail('publication_unverified')
