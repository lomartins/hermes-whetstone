import unittest
import tempfile
import base64

import json

import subprocess

import sys

from pathlib import Path

from whetstone.improver.privacy import check, issue_may_start

def make_private(tmp_path):
    (tmp_path / 'denylist.txt').write_text('Zürich Qzv\nQzvx\n')
    return tmp_path

SECRET = 'Zürich' + ' Qzv'


class GateTests(unittest.TestCase):
    def temp_path(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_every_first_push_file_passes_the_gate(self):
        tmp_path = self.temp_path()
        repo = Path(__file__).resolve().parents[2]
        private = tmp_path / 'private'
        private.mkdir()
        (private / 'denylist.txt').write_text('Wzx fixture ' + tmp_path.name)
        if (repo / '.git').exists():
            listing = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--deduplicate'], cwd=repo)
            paths = [Path(x.decode()) for x in listing.split(b'\0') if x]
        else:
            paths = [p.relative_to(repo) for p in repo.rglob('*') if p.is_file() and p.suffix != '.pyc']
        assert paths
        assert not check(files=[repo / p for p in paths], home=private, repo=repo)
        assert not check(home=private, payloads=((p.as_posix(), (repo / p).read_bytes()) for p in paths), external_scan=True)

    def test_private_state_is_ignored(self):
        repo = self.temp_path()
        source = Path(__file__).resolve().parents[2] / '.gitignore'
        (repo / '.gitignore').write_bytes(source.read_bytes())
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        paths = ['engram.sqlite3', 'engram.sqlite3-wal', 'plugin-data/example', 'quota.json', 'digest.json',
                 'proposals.json', 'execution.json', 'feedback.json', 'undo-fixture.json', 'actions.lock']
        result = subprocess.run(['git', 'check-ignore', '--no-index', *paths], cwd=repo, text=True, capture_output=True)
        assert result.stdout.splitlines() == paths

    def test_common_credentials(self):
        cases = [
            lambda: json.dumps({'password': 'x' * 24}),
            lambda: json.dumps({'api_key': 'x' * 24}),
            lambda: 'token' + ': ' + 'x' * 24,
            lambda: 'SECRET' + '=' + 'x' * 24,
            lambda: 'AI' + 'za' + 'A' * 35,
            lambda: 'h' + 'f_' + 'A' * 34,
            lambda: 'gl' + 'pat-' + 'a' * 24,
            lambda: 'np' + 'm_' + 'A' * 36,
            lambda: '123456789' + ':' + 'A' * 35,
            lambda: 'https://' + 'foo' + ':bar' + chr(64) + 'example.invalid',
            lambda: 'Bearer ' + '\n' + 'A' * 24,
            lambda: 'gh' + 'p_' + 'A' * 18 + '\n' + 'B' * 18,
            lambda: 'https://' + 'hooks' + '.slack.com/services/' + 'T' * 8 + '/' + 'B' * 8 + '/' + 'x' * 24,
            lambda: base64.b64encode(b'openssh-key-v1' + bytes(1) + b'fixture body').decode(),
        ]
        for index, make in enumerate(cases):
            with self.subTest(case=index):
                private = make_private(self.temp_path())
                assert check(make(), home=private)

    def test_reviewed_privacy_variants(self):
        cases = [
            lambda: json.dumps(SECRET),
            lambda: SECRET.replace('ü', '&' + 'uuml;'),
            lambda: SECRET.replace('Z', '&' + '#90;'),
            lambda: SECRET.replace('ü', '%' + 'C3%' + 'BC'),
            lambda: base64.b64encode(SECRET.encode()).decode(),
            lambda: SECRET.encode().hex(),
            lambda: SECRET.encode('utf-7').decode(),
            lambda: 'Qz' + '\n' + 'vx',
            lambda: 'Zür' + '<!' + '-- divider -->' + 'ich Qzv',
            lambda: 'Zür' + '\n+ ' + 'ich Qzv',
            lambda: 'h' + chr(0x43e) + 'st',
            lambda: 'h' + chr(0x3bf) + 'st',
            lambda: 'fixture' + '@\n' + 'example.invalid',
            lambda: 'fixture arro' + 'ba example.invalid',
            lambda: '11 99999-\n' + '7777',
            lambda: '.'.join(['11', *(['99'] * 5)]),
            lambda: ' '.join(['one'] * 2 + ['nine'] * 5 + ['seven'] * 4),
            lambda: ' '.join(['um'] * 2 + ['nove'] * 5 + ['sete'] * 4),
            lambda: 'CNPJ ' + '12.345.678' + '/0001-90',
            lambda: 'CEP ' + '12345' + '-678',
            lambda: 'RG ' + '12.345.678' + '-9',
            lambda: 'plate ' + 'ABC' + '1D23',
            lambda: 'born ' + '1990-' + '01-01',
            lambda: '01:23:' + '45:67:89:ab',
            lambda: 'mymachine.' + 'local',
            lambda: '$' + 'HOME/foo',
            lambda: '/run/' + 'media/fixture',
            lambda: '/m' + 'nt/fixture',
            lambda: '-ho' + 'me-fixture-project',
            lambda: 'data:' + 'image/png;' + 'base64,AAAA',
        ]
        for index, make in enumerate(cases):
            with self.subTest(case=index):
                private = make_private(self.temp_path())
                assert check(make(), home=private)

    def test_requested_parent_is_scanned(self):
        private = make_private(self.temp_path())
        folder = private / SECRET
        folder.mkdir()
        path = folder / 'clean.txt'
        path.write_text('ordinary')
        assert check(files=path, home=private)

    def test_hostile_inputs_finish_with_linear_growth(self):
        private = make_private(self.temp_path())
        code = ('from whetstone.improver.privacy import check; from pathlib import Path; import sys; '
                'p=Path(sys.argv[1]); '
                'check(" "*120000 + "a"*120000 + ":"*120000 + "-"*120000 + "\\n"*120000, home=p); '
                'check("cpf"+" "*30000+"! cep"+" "*30000+"! born"+" "*30000+"!", home=p)')
        result = subprocess.run([sys.executable, '-c', code, str(private)], timeout=5, capture_output=True)
        assert result.returncode == 0, result.stderr

    def test_outsider_cannot_reuse_approval_for_edited_title_or_body(self):
        from hashlib import sha256

        title, body = 'Original title', 'Original body'
        digest = sha256(json.dumps([title, body], ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()
        label = {'event': 'labeled', 'actor': {'login':'owner'}, 'label': {'name':'approved'},
                 'created_at': '2025-01-01T12:00:00Z'}
        def allowed(t, b):
            return issue_may_start('outsider', 'owner', ['approved'], title=t, body=b, approved_digest=digest,
                                   edited_at=None, fetch_page=lambda _: ([label], None))
        assert allowed(title, body)
        assert not allowed(title + ' edit', body)
        assert not allowed(title, body + ' edit')
