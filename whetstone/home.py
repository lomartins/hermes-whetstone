"""Shared private-state paths. Only an unset variable selects the default."""
import os
import sys
from functools import lru_cache
from pathlib import Path


def _absolute(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError('home must be a non-empty absolute path')
    return path


def hermes_home():
    return _absolute(os.environ['HERMES_HOME'] if 'HERMES_HOME' in os.environ else '~/.hermes')


@lru_cache(maxsize=1)
def _announce_legacy():
    print('Using the legacy engram data directory in place.', file=sys.stderr)


def data_home(home=None):
    if home is not None:
        return _absolute(home)
    if 'WHETSTONE_HOME' in os.environ:
        return _absolute(os.environ['WHETSTONE_HOME'])
    base = hermes_home() / 'plugin-data'
    current, legacy = base / 'whetstone', base / 'engram'
    if not os.path.lexists(current) and not legacy.is_symlink() and legacy.is_dir():
        _announce_legacy()
        return legacy
    return current
