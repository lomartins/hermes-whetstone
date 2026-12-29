"""Bounded signature scanner; not proof that text has no secrets.

Cannot identify arbitrary unlabelled credentials, encrypted or custom encodings,
semantic paraphrases, arbitrary fragmentation, or secrets shown as pixels.
"""

import re
import shutil

from .executors import capture

# Fixed-width separators and left token boundaries avoid retrying a match at
# every offset of an attacker-controlled run. Scan normalized text as well.
CREDENTIAL = re.compile(
    r'(?<![\w-])(?:'
    r'(?:g[\s._-]{0,4}h[\s._-]{0,4}[pousr]|github[\s._-]{0,4}pat)[\s._-]{1,4}[a-z0-9_-]{24,}|'
    r's[\s._-]{0,4}k[\s._-]{1,4}(?:(?:proj|ant)[\s._-]{1,4})?[a-z0-9_-]{20,}|'
    r'xox[baprs][\s._-]{1,4}[a-z0-9-]{12,}|a[\s._-]{0,4}k[\s._-]{0,4}i[\s._-]{0,4}a[\s._-]{0,4}[a-z0-9]{16}|'
    r'(?:aiza[a-z0-9_-]{35}|hf_[a-z0-9]{20,}|glpat-[a-z0-9_-]{20,}|npm_[a-z0-9]{30,})|'
    r'[0-9]{6,12}:[a-z0-9_-]{30,}|'
    r'eyj[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}|'
    r'(?:[a-z][a-z0-9]{0,31}_){0,3}(?:api[ _-]?key|access[ _-]?token|client[ _-]?secret|password|passwd|authorization|token|secret)[\'\"]?\s?[=:]\s?(?:bearer\s)?(?:[\'\"][^\r\n\'\"]{9,}[\'\"]|[a-z0-9_./+!=@$%~-]{10,}(?![a-z0-9_./+!=@$%~(-]))|'
    r'bearer\s[a-z0-9_.+/=-]{16,})|'
    r'://[^\s:@/]{1,128}:[^\s@/]{1,128}@|'
    r'hooks\.slack\.com/services/[a-z0-9]+/[a-z0-9]+/[a-z0-9]+', re.I)
KEY_HEADER = re.compile(r'(?<!-)-{2,}\s?begin\s+(?:(?:rsa|ec|dsa|openssl|openssh|encrypted|pgp)\s+)?private\s+key(?:\s+block)?\s?-{2,}')
SPLIT_GITHUB = re.compile(r'(?<![\w-])(?:gh[pousr]_|github_pat_)[a-z0-9_-]{1,70}\s+[a-z0-9_-]{1,70}', re.I)


def credential(text):
    if CREDENTIAL.search(text):
        return True
    for match in SPLIT_GITHUB.finditer(text):
        if sum(map(len, match.group().split())) >= 28:
            return True
    return False


def external(raw):
    """Use built-in gitleaks rules, not config/ignores from the target tree."""
    binary = shutil.which('gitleaks')
    if binary is None:
        return None
    result = capture([binary, 'stdin', '--no-banner', '--log-level', 'error', '--redact=100',
                      '--ignore-gitleaks-allow', '--gitleaks-ignore-path', '/dev/null',
                      '--exit-code', '20', '--max-decode-depth', '0'], stdin=raw, cwd='/',
                     env={'PATH': '/usr/bin:/bin'}, timeout=8, max_output=64 << 10)
    if not result.error_class and result.returncode == 0:
        return None
    return 'external_secret' if not result.error_class and result.returncode == 20 else 'external_scanner_error'
