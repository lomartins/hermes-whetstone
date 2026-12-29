"""File modes, WAL setup and the cross-database purge barrier (Linux)."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import sqlite3


def private_directory(path):
    if not path.parent.exists():
        private_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError('expected a private directory')
    path.chmod(0o700)


@contextmanager
def barrier(home, exclusive=False):
    # Readers can run together. Only initialization and erasure need exclusion.
    fd = os.open(home/'purge.lock', os.O_RDWR|os.O_NOFOLLOW|os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def connect(path, schema, version):
    # Purge relies on FTS5 secure-delete. It exists since 3.42, but up to 3.46.0
    # the index fails its own integrity check after a correction or a purge.
    if sqlite3.sqlite_version_info < (3, 46, 1):
        raise RuntimeError(f'the memory graph needs SQLite 3.46.1 or newer, found {sqlite3.sqlite_version}')
    fd = os.open(path, os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd,0o600)
    finally:
        os.close(fd)
    db = sqlite3.connect(path,timeout=10,isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        db.execute('PRAGMA busy_timeout=10000')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA temp_store=MEMORY')
        current = db.execute('PRAGMA user_version').fetchone()[0]
        if not current:
            db.executescript(schema)
        elif current != version:
            raise ValueError('unsupported prototype schema; use a fresh synthetic data directory')
        for suffix in ('-wal','-shm'):
            sidecar=Path(str(path)+suffix)
            if sidecar.exists():
                sidecar.chmod(0o600)
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def transaction(db, immediate=True):
    db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise
