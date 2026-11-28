"""UNREVIEWED fixture seed for a disposable GitHub-hosted VM only.

Copy this file into the synthetic service checkout and call it as ExecStartPre
inside the synthetic portal unit. It never accepts a caller-selected vault path.
The harness must first refuse any existing portal unit/state paths; flags alone
do not prove a machine is disposable.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

VAULT = '/var/lib/3dprinta-portal/vault.sqlite'
MARKER = '/var/lib/3dprinta-portal/.catalog-synthetic-fixture'
SLOTS = {'content_factory_catalog_openai': 'sk-synthetic-openai-key-only',
         'content_factory_catalog_gemini': 'synthetic-gemini-key-only'}
ROTATED = {'content_factory_catalog_openai': 'sk-synthetic-openai-next-only',
           'content_factory_catalog_gemini': 'synthetic-gemini-next-only'}


def _environment():
    if (sys.platform != 'linux'
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('CATALOG_SYNTHETIC_STAGING') != '1'
            or os.environ.get('VAULT_PATH') != VAULT):
        raise RuntimeError('Synthetic portal fixture unavailable')
    import content_factory_catalog_invocation
    if content_factory_catalog_invocation.current() is None:
        raise RuntimeError('Synthetic portal unit unavailable')


def _marker_digest():
    credentials = os.environ.get('CREDENTIALS_DIRECTORY')
    if not credentials or not os.path.isabs(credentials):
        raise RuntimeError('Synthetic credential unavailable')
    path = os.path.join(credentials, 'fixture-marker')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        raw = os.read(fd, 65)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid()) or len(raw) != 32):
            raise RuntimeError('Invalid synthetic marker credential')
        return hashlib.sha256(raw).hexdigest().encode('ascii')
    finally:
        os.close(fd)


def _verify_marker(expected):
    fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        raw = os.read(fd, 65)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                or len(raw) != 64 or not hmac.compare_digest(raw, expected)):
            raise RuntimeError('Invalid synthetic vault marker')
    finally:
        os.close(fd)


def verify_existing():
    """Read-only ownership and synthetic contents checks before WSGI init."""
    _environment()
    _verify_marker(_marker_digest())
    info = os.lstat(VAULT)
    if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.geteuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise RuntimeError('Invalid synthetic vault')
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from portal import secret_file
    key = secret_file('VAULT_KEY_FILE', True)
    if len(key) != 32: raise RuntimeError('Invalid synthetic vault key')
    with closing(sqlite3.connect('file:' + VAULT + '?mode=ro', uri=True, timeout=.5)) as db:
        for slot, expected in SLOTS.items():
            row = db.execute('SELECT blob FROM vault WHERE provider=?', (slot,)).fetchone()
            if row is None: raise RuntimeError('Synthetic key unavailable')
            blob = bytes(row[0])
            values = json.loads(AESGCM(key).decrypt(blob[:12], blob[12:], slot.encode()))
            if values not in ({'api_key': expected}, {'api_key': ROTATED[slot]}):
                raise RuntimeError('Unexpected synthetic vault')


def seed():
    if len(sys.argv) != 1: raise RuntimeError('Unexpected synthetic seed arguments')
    _environment()
    digest = _marker_digest()
    if os.path.lexists(MARKER):
        verify_existing()
        return
    # Never open or initialize a pre-existing vault without our marker.
    fd = os.open(VAULT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    os.close(fd)
    from portal import Vault, secret_file
    vault = Vault(VAULT, secret_file('VAULT_KEY_FILE', True))
    for slot, key in SLOTS.items():
        vault.save(slot, {'api_key': key})
    fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if os.write(fd, digest) != len(digest): raise OSError('Synthetic marker write failed')
        os.fsync(fd)
    finally:
        os.close(fd)
    parent = os.open(os.path.dirname(MARKER), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try: os.fsync(parent)
    finally: os.close(parent)
    verify_existing()


def seed_session(login):
    """Create one short synthetic browser session, only after fixture guards."""
    verify_existing()
    auth_path = '/var/lib/3dprinta-portal/auth.sqlite'
    if getattr(login, 'db', None) != auth_path:
        raise RuntimeError('Unexpected synthetic authentication database')
    info = os.lstat(auth_path)
    if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.geteuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise RuntimeError('Invalid synthetic authentication database')
    directory = os.environ.get('CREDENTIALS_DIRECTORY', '')
    if not os.path.isabs(directory): raise RuntimeError('Synthetic credential unavailable')
    fd = os.open(os.path.join(directory, 'fixture-session'), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        raw = os.read(fd, 44)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid()) or not re.fullmatch(rb'[A-Za-z0-9_-]{43}', raw)):
            raise RuntimeError('Invalid synthetic session credential')
    finally:
        os.close(fd)
    digest = login.digest(raw.decode('ascii'))
    if not re.fullmatch(r'[a-f0-9]{64}', digest): raise RuntimeError('Invalid synthetic session hash')
    with closing(login.connect()) as db, db:
        db.execute('INSERT OR REPLACE INTO sessions(hash,expires,csrf) VALUES(?,?,?)',
                   (digest, login.clock() + 300, secrets.token_urlsafe(24)))


if __name__ == '__main__':
    try:
        seed()
    except Exception:
        # No secrets, credential paths or provider responses in logs.
        raise SystemExit(1)
