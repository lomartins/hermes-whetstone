"""Bounded, non-interactive, read-oriented CLI adapters."""

import base64
import json
import math
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ._private import data_home, private_dir
from .collect import error_class

VENDORS = {'claude': 'anthropic', 'codex': 'openai', 'agy': 'google', 'opencode': 'opencode-go'}


@dataclass(frozen=True)
class Capture:
    stdout: str | bytes
    stderr: str
    returncode: int | None
    duration_seconds: float
    error_class: str | None = None


@dataclass(frozen=True)
class Execution:
    provider: str
    model: str
    text: str
    stdout: str
    stderr: str
    returncode: int | None
    duration_seconds: float
    usage: dict = field(default_factory=dict)
    conversation_id: str | None = None
    error_class: str | None = None

    @property
    def ok(self):
        return self.error_class is None


def capture(argv: list[str], *, stdin: bytes = b'', cwd: Path | None = None,
            timeout: float = 30, max_output: int = 1 << 20, env=None, binary=False) -> Capture:
    """Use bounded pipe reads and kill the full process group on failure/timeout."""
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) for arg in argv):
        raise TypeError('argv must be a nonempty list of strings')
    if not math.isfinite(timeout) or timeout <= 0 or type(max_output) is not int or max_output <= 0:
        raise ValueError('timeout and output cap must be finite and positive')
    start = time.monotonic()
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
                                   env=env, start_new_session=True, shell=False)
    except OSError as exc:
        code = 'cli_not_found' if isinstance(exc, FileNotFoundError) else 'launch_error'
        return Capture(b'' if binary else '', '', None, time.monotonic() - start, code)
    deadline = start + timeout
    buffers = {'stdout': bytearray(), 'stderr': bytearray()}
    remaining = max_output
    offset = 0
    failure = None

    def kill_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        with selectors.DefaultSelector() as selector:
            for stream, events, name in ((process.stdin, selectors.EVENT_WRITE, 'stdin'),
                                          (process.stdout, selectors.EVENT_READ, 'stdout'),
                                          (process.stderr, selectors.EVENT_READ, 'stderr')):
                if stream is not None:
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, events, name)
            while selector.get_map() and failure is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    failure = 'timeout'
                    break
                for key, _ in selector.select(left):
                    stream, name = key.fileobj, key.data
                    if name == 'stdin':
                        try:
                            offset += os.write(key.fd, stdin[offset:offset + 32768])
                        except BrokenPipeError:
                            offset = len(stdin)
                        except BlockingIOError:
                            continue
                        if offset == len(stdin):
                            selector.unregister(stream)
                            stream.close()
                    else:
                        try:
                            chunk = os.read(key.fd, min(65536, remaining + 1))
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(stream)
                            stream.close()
                            continue
                        buffers[name].extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            failure = 'output_limit'
                            break
                        remaining -= len(chunk)
        if failure is None:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                failure = 'timeout'
        if failure:
            kill_group()
    except BaseException:
        kill_group()
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        process.wait()
    stdout = bytes(buffers['stdout'])
    return Capture(stdout if binary else stdout.decode('utf-8', 'replace'),
                   buffers['stderr'].decode('utf-8', 'replace'), process.returncode,
                   time.monotonic() - start, failure)


def claude_command(model=None, prompt=None):
    return ['claude', '-p', *([] if prompt is None else [prompt]),
            *([] if model is None else ['--model', model]), '--output-format', 'stream-json', '--verbose',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--disable-slash-commands',
            '--setting-sources', '', '--tools', '', '--no-session-persistence']


def _invocation(provider, prompt, model):
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/#@+-]{0,159}', model)):
        raise ValueError('invalid model identifier')
    instruction = 'Do not use tools or access files. Answer using only the inline prompt below.\n\n' + prompt
    args = [] if model is None else ['--model', model]
    env = None
    if provider == 'claude':
        command = [*claude_command(model), '--max-turns', '1', '--permission-mode', 'plan']
    elif provider == 'codex':
        command = ['codex', '--ask-for-approval', 'never', 'exec', '--json', '--ephemeral',
                   '--sandbox', 'read-only', '--skip-git-repo-check', '--ignore-user-config', '--ignore-rules', *args, '-']
    elif provider == 'agy':
        # agy requires a prompt argument for JSON mode. Its stream-JSON mode
        # accepts stdin and wraps the same status/response/usage result object.
        command = ['agy', '--mode', 'plan', '--sandbox', '--no-server', '--disable-slash-commands',
                   '--input-format', 'stream-json', '--output-format', 'stream-json', *args, '--print=']
        instruction = json.dumps({'event': 'user', 'message': {'role': 'user', 'content': instruction}}) + '\n'
    elif provider == 'opencode':
        if not model or not model.startswith('opencode-go/'):
            raise ValueError('OpenCode requires an explicit opencode-go model')
        command = ['opencode', '--standalone', 'run', '--archived', '--format', 'json', *args]
        env = {**os.environ, 'OPENCODE_PERMISSION': '{"*":"deny"}', 'OPENCODE_DISABLE_PROJECT_CONFIG': 'true'}
    else:
        raise ValueError('unknown executor')
    return command, instruction.encode('utf-8'), env


def _events(text):
    def flatten(data):
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        return [data] if isinstance(data, dict) else []

    try:
        return flatten(json.loads(text))
    except (ValueError, RecursionError):
        events = []
        for line in text.splitlines():
            try:
                events.extend(flatten(json.loads(line)))
            except (ValueError, RecursionError):
                continue
        return events


def _model(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/#@+-]{0,159}', value) else None


def interpret(provider, output: Capture) -> Execution:
    text, conversation, failure = '', None, output.error_class
    models, usage = set(), {}
    denied = bool(re.search(r'auto.denied|tool.{0,40}denied|(?:tool|permission) .{0,40}not allowed', output.stderr, re.I))

    def observe(model):
        if _model(model):
            models.add(model)

    def account(data):
        if isinstance(data, dict):
            usage.update({k: v for k, v in data.items()
                          if type(v) is int and v >= 0 and re.fullmatch(r'(?:[a-z_]*tokens[a-z_]*|input|output|reasoning|total|cache_read|cache_write)', k)})

    if not failure:
        if output.returncode != 0:
            failure = 'tool_denied' if denied else error_class(output.stderr, 'nonzero_exit')
        elif not output.stdout.strip():
            failure = 'tool_denied' if denied else 'empty_output'
    if not failure:
        for event in _events(output.stdout):
            kind = event.get('type', event.get('event'))
            if provider == 'claude' and kind == 'result':
                text, conversation = event.get('result'), event.get('session_id')
                if event.get('is_error') or event.get('subtype', 'success') != 'success':
                    failure = 'cli_result_error'
                metadata = event.get('modelUsage')
                if isinstance(metadata, dict):
                    for model in metadata:
                        observe(model)
                account(event.get('usage'))
            elif provider == 'agy' and (kind == 'result' or 'response' in event):
                result = event.get('result', event)
                if not isinstance(result, dict):
                    continue
                text, conversation = result.get('response'), result.get('conversation_id')
                if str(result.get('status', '')).casefold() not in {'ok', 'success', 'completed', 'done'}:
                    failure = 'tool_denied' if denied else error_class(result.get('error'), 'cli_result_error')
                observe(result.get('model'))
                account(result.get('usage'))
            elif provider == 'codex':
                if kind == 'thread.started':
                    conversation = event.get('thread_id')
                    observe(event.get('model'))
                elif kind == 'item.completed' and isinstance(event.get('item'), dict):
                    item = event['item']
                    if item.get('type') == 'agent_message':
                        text = item.get('text')
                        observe(item.get('model'))
                elif kind == 'turn.completed':
                    observe(event.get('model'))
                    account(event.get('usage'))
                elif kind == 'turn.failed':
                    failure = 'cli_result_error'
            elif provider == 'opencode':
                part = event.get('part')
                if not isinstance(part, dict):
                    part = {}
                conversation = event.get('sessionID', conversation)
                if kind == 'text' and isinstance(part.get('text'), str):
                    text = (text or '') + part['text']
                elif kind == 'step_finish':
                    observe(part.get('modelID') or event.get('modelID'))
                    tokens = part.get('tokens')
                    if isinstance(tokens, dict):
                        cache = tokens.get('cache')
                        if isinstance(cache, dict):
                            account({'cache_read': cache.get('read'), 'cache_write': cache.get('write')})
                        account(tokens)
                elif kind == 'error':
                    failure = 'cli_result_error'
        if not isinstance(text, str) or not text.strip():
            text = ''
            failure = 'tool_denied' if denied else failure or 'empty_response'
    return Execution(provider, ','.join(sorted(models)) or 'unverified', text, output.stdout, output.stderr,
                     output.returncode, output.duration_seconds, usage,
                     conversation if isinstance(conversation, str) else None, failure)


SANDBOX_HOME = str(Path('/') / 'home' / 'worker')
LOGIN = {provider: (source, str(Path(SANDBOX_HOME) / source)) for provider, source in {
    'claude': '.claude/.credentials.json', 'codex': '.codex/auth.json',
    'agy': '.config/antigravity/credential-user-scope', 'opencode': '.local/share/opencode/auth.json',
}.items()}


def _regular(path):
    try:
        return path.resolve(strict=True) == path.absolute() and stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _binary(command):
    resolved = shutil.which(command)
    if not resolved:
        raise FileNotFoundError('executor unavailable')
    binary = Path(resolved).resolve(strict=True)
    if command == 'codex' and binary.name == 'codex.js':
        package = binary.parent.parent / 'node_modules' / '@openai'
        candidates = [p for p in package.glob('codex-linux-*/vendor/*-linux-*/bin/codex') if _regular(p)]
        if len(candidates) != 1:
            raise FileNotFoundError('Codex native launcher unavailable')
        binary = candidates[0]
    if not _regular(binary):
        raise FileNotFoundError('executor unavailable')
    return binary


def sandbox_argv(argv: list[str], *, checkout: Path, login=None, env=None, binary: Path | None = None,
                 proxy: Path | None = None) -> list[str]:
    """Isolate the host network; optionally expose the checked HTTPS relay only."""
    bwrap = next((str(p) for p in (Path('/usr/bin/bwrap'), Path('/bin/bwrap')) if p.is_file()), None)
    if not bwrap:
        raise FileNotFoundError('bubblewrap required; no unsandboxed fallback')
    command = [bwrap, '--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
               '--hostname', 'whetstone-worker', '--new-session', '--clearenv', '--ro-bind', '/usr', '/usr',
               '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp', '--tmpfs', str(Path(SANDBOX_HOME).parent),
               '--dir', SANDBOX_HOME, '--dir', '/workspace', '--ro-bind', str(checkout), '/checkout',
               '--setenv', 'PATH', '/usr/bin:/bin', '--setenv', 'HOME', SANDBOX_HOME,
               '--setenv', 'XDG_CONFIG_HOME', SANDBOX_HOME + '/.config',
               '--setenv', 'XDG_DATA_HOME', SANDBOX_HOME + '/.local/share',
               '--setenv', 'TMPDIR', '/tmp', '--setenv', 'LANG', 'C.UTF-8', '--chdir', '/workspace']
    for target in ('bin', 'sbin', 'lib', 'lib64'):
        host = Path('/') / target
        if host.is_symlink() and host.resolve().is_relative_to('/usr'):
            command.extend(['--symlink', str(host.resolve()), str(host)])
        elif host.is_dir() and not host.is_symlink():
            command.extend(['--ro-bind', str(host), str(host)])
    for name in ('/etc/ssl/certs', '/etc/ca-certificates'):
        if Path(name).exists():
            command.extend(['--ro-bind', name, name])
    if login is not None:
        source, dest = login
        if dest not in {target for _, target in LOGIN.values()} or not _regular(source):
            raise ValueError('unsafe sandbox login mount')
        command.extend(['--ro-bind', str(source), dest])
    for name in ('OPENCODE_PERMISSION', 'OPENCODE_DISABLE_PROJECT_CONFIG'):
        if env and name in env:
            command.extend(['--setenv', name, env[name]])
    if binary is not None:
        command.extend(['--ro-bind', str(binary), '/runner/cli'])
        argv = ['/runner/cli', *argv[1:]]
    if proxy is not None:
        from ._network import BRIDGE
        command.extend(['--ro-bind', str(proxy), '/runner/relay.sock'])
        argv = ['/usr/bin/python3', '-I', '-c', BRIDGE, *argv]
    return [*command, '--', *argv]


def _clean_checkout(repo, folder, deadline, *, commit=None, tree=None):
    folder.mkdir(mode=0o700)
    if repo is None:
        return

    def git(*args):
        wait = deadline - time.monotonic()
        if wait <= 0:
            raise TimeoutError('checkout deadline')
        return ['git', '--no-replace-objects', '--no-optional-locks', '-C', str(repo), *args], wait

    source = commit or tree
    if source is not None and not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', source):
        raise ValueError('expected a full object ID')
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_GRAFT_FILE='/dev/null')
    command, wait = git('rev-parse', '--verify', (source or 'HEAD') + ('^{tree}' if tree else '^{commit}'))
    rev = capture(command, timeout=wait, max_output=4096, env=env)
    oid = rev.stdout.strip()
    if rev.returncode or rev.error_class or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', oid) or (source is not None and oid != source):
        raise ValueError('no clean committed checkout')
    command, wait = git('ls-tree', '-r', '-l', '-z', oid)
    listed = capture(command, timeout=wait, max_output=2 << 20, env=env)
    if listed.returncode or listed.error_class:
        raise ValueError('cannot inspect checkout')
    total = 0
    entries = listed.stdout.split('\0')
    if entries.pop() or len(entries) > 6000:
        raise ValueError('invalid checkout listing')
    for line in entries:
        header, name = line.split('\t', 1)
        mode, kind, oid, size = header.split()
        if mode not in {'100644', '100755'} or kind != 'blob':
            raise ValueError('unsupported checkout entry')
        total += int(size)
        if total > 32 << 20:
            raise ValueError('checkout too large')
        parts = name.split('/')
        if {'', '.', '..', '.git'}.intersection(parts) or '\ufffd' in name:
            raise ValueError('unsafe checkout entry')
        command, wait = git('cat-file', 'blob', oid)
        result = capture(command, timeout=wait, max_output=int(size) + 1, binary=True, env=env)
        if result.returncode or result.error_class or len(result.stdout) != int(size):
            raise ValueError('cannot export committed blob')
        target = folder.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as dest:
            dest.write(result.stdout)
        target.chmod(0o700 if mode == '100755' else 0o600)


def route_identity(result, requested, pins):
    """Attribute an explicitly pinned invocation, not an unattested model ID.

    The caller owns the fixed upstream mapping; never accept pins from a model.
    A conflicting reported ID on a multiplexer invalidates that attribution.
    """
    if not result.ok or not _model(requested):
        return None
    reported = result.model != 'unverified'
    if result.provider in ('claude', 'codex'):
        vendor = VENDORS[result.provider]
    elif result.provider == 'opencode' and requested.startswith('opencode-go/'):
        vendor = pins.get(requested)
        if not vendor or reported and result.model not in (requested, requested.split('/', 1)[1]):
            return None
    else:
        return None
    return vendor, result.model if reported else requested, 'reported' if reported else 'requested'


def _login_ready(provider, raw, deadline):
    """Fail closed when a read-only OAuth credential may refresh in a run."""
    try:
        data = json.loads(raw)
        if provider == 'claude':
            expiry = data['claudeAiOauth']['expiresAt'] / 1000
        elif provider == 'codex':
            token = data['tokens']['access_token'].split('.')[1]
            expiry = json.loads(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4)))['exp']
        elif provider == 'opencode':
            auth = data.get('opencode-go', {})
            if auth.get('type') == 'api' and auth.get('key'):
                return True  # not refreshable; billing eligibility is separate
            expiry = auth['expires'] / 1000
        else:
            return False  # no verified expiration format for this provider
        return type(expiry) in (float, int) and math.isfinite(expiry) and expiry > deadline + 300
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return False


def execute(provider: str, prompt: str, *, model: str | None = None, home: Path | None = None,
            repo: Path | None = None, timeout: float = 90, max_output: int = 1 << 20) -> Execution:
    from ._network import HOSTS, relay

    argv, stdin, env = _invocation(provider, prompt, model)
    start = time.monotonic()
    base = private_dir(home if home is not None else data_home())
    with tempfile.TemporaryDirectory(prefix='executor-', dir=base) as directory:
        try:
            folder = Path(directory) / 'clean'
            _clean_checkout(repo, folder, start + timeout)
            source, dest = LOGIN[provider]
            login = Path.home() / source
            if not _regular(login):
                raise FileNotFoundError('CLI subscription login unavailable')
            fd = os.open(login, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError('unsafe login')
                raw = stream.read((1 << 20) + 1)
            if len(raw) > 1 << 20 or not _login_ready(provider, raw, time.time() + timeout):
                return interpret(provider, Capture('', '', None, time.monotonic() - start, 'login_refresh_required'))
            snapshot = Path(directory) / 'login'
            with os.fdopen(os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(raw)
            binary = _binary(argv[0])
            left = start + timeout - time.monotonic()
            if left <= 0:
                raise TimeoutError('executor setup deadline')
        except TimeoutError:
            return interpret(provider, Capture('', '', None, time.monotonic() - start, 'timeout'))
        except (OSError, ValueError):
            return interpret(provider, Capture('', '', None, time.monotonic() - start, 'sandbox_setup'))
        try:
            with relay(Path(directory), deadline=start + timeout, hosts=HOSTS.get(provider, ())) as proxy:
                sandboxed = sandbox_argv(argv, checkout=folder, login=(snapshot, dest), env=env, binary=binary, proxy=proxy)
                return interpret(provider, capture(sandboxed, stdin=stdin, env={'PATH': '/usr/bin'}, cwd=Path(directory),
                                                   timeout=max(.001, start + timeout - time.monotonic()), max_output=max_output))
        except (OSError, ValueError):
            return interpret(provider, Capture('', '', None, time.monotonic() - start, 'sandbox_setup'))
