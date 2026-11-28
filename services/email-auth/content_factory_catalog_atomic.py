"""Atomic catalog state in the existing encrypted vault; not wired by itself.

The caller MUST provide an authoritative current-invocation check.  Every
writer, including vault restoration, must be stopped before the vault file is
replaced. Network work is deliberately outside SQLite transactions.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date

from content_factory_model_catalog import _safe_id

_SLOTS = {'openai': 'content_factory_catalog_openai', 'gemini': 'content_factory_catalog_gemini'}
_EPOCH = re.compile(r'[a-f0-9]{32}\Z')
_KEY = re.compile(r'[!-~]{8,2048}\Z')
_COOLDOWN = 3600
_MAX_ATTEMPTS = 3


def _valid_ids(ids, key):
    if not isinstance(ids, list) or not ids or len(ids) > 5000:
        return False
    # Reject even embedded, case-transformed fragments; do not rely solely on
    # well-known key prefixes or expose untrusted provider responses to HTML.
    lowered = key.lower()
    fragments = {lowered[i:i + 8] for i in range(len(lowered) - 7)}
    for item in ids:
        if not _safe_id(item, key): return False
        text = item.lower()
        if any(text[i:i + 8] in fragments for i in range(len(text) - 7)): return False
    return True


def _valid_day(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


@dataclass(frozen=True)
class Claim:
    provider: str
    version: str
    nonce: str
    epoch: str
    day: str
    started: int
    expires: int
    api_key: str = field(repr=False, compare=False)


class AtomicCatalog:
    """Never initialize a vault or store a plaintext key; one DB is the boundary."""
    def __init__(self, vault, epoch, assert_current, *, clock=time.time, path_verifier=None):
        if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch) or not callable(assert_current):
            raise ValueError('Verified service invocation required')
        if not isinstance(getattr(vault, 'path', None), str) or not hasattr(vault, 'aead'):
            raise ValueError('Vault unavailable')
        if path_verifier is None:
            import content_factory_budget_vault
            path_verifier = lambda v: content_factory_budget_vault._base(v, content_factory_budget_vault.VAULT_PATH)
        if not callable(path_verifier): raise ValueError('Vault verifier required')
        self.vault, self.epoch, self.assert_current, self.clock, self.path_verifier = vault, epoch, assert_current, clock, path_verifier

    def _check(self):
        if self.assert_current(self.epoch) is not True:
            raise RuntimeError('Invocation unavailable')

    def _open(self):
        # Existing vault only; don't silently create a replacement after restore.
        from pathlib import Path
        self.path_verifier(self.vault)
        before = os.lstat(self.vault.path)
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode) or before.st_nlink != 1:
            raise ValueError('Invalid vault')
        db = sqlite3.connect(Path(self.vault.path).resolve().as_uri() + '?mode=rw', uri=True, timeout=.2)
        try:
            self.path_verifier(self.vault)
            after = os.lstat(self.vault.path)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ValueError('Vault changed during open')
            return db
        except BaseException:
            db.close()
            raise

    def _state_slot(self, provider):
        if provider not in _SLOTS: raise ValueError('Invalid provider')
        return 'content_factory_catalog_atomic_' + provider

    def _decrypt(self, blob, slot):
        if not isinstance(blob, bytes) or not 29 <= len(blob) <= 1048576: raise ValueError('Invalid vault entry')
        return json.loads(self.vault.aead.decrypt(blob[:12], blob[12:], slot.encode()))

    def _encrypt(self, value, slot):
        nonce = secrets.token_bytes(12)
        raw = json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode()
        if len(raw) > 524288: raise ValueError('Catalog too large')
        return nonce + self.vault.aead.encrypt(nonce, raw, slot.encode())

    def _load(self, db, provider):
        slot = _SLOTS[provider]
        row = db.execute('SELECT blob FROM vault WHERE provider=?', (slot,)).fetchone()
        if row is None: return None, None, None
        blob = bytes(row[0]); values = self._decrypt(blob, slot)
        key = values.get('api_key') if isinstance(values, dict) else None
        if not isinstance(key, str) or not _KEY.fullmatch(key): raise ValueError('Invalid catalog credential')
        version = hashlib.sha256(blob).hexdigest()
        state_slot = self._state_slot(provider)
        state_row = db.execute('SELECT blob FROM vault WHERE provider=?', (state_slot,)).fetchone()
        state = self._decrypt(bytes(state_row[0]), state_slot) if state_row else None
        # Never return content from a different invocation or credential version.
        if not isinstance(state, dict):
            state = {'epoch': self.epoch, 'version': version, 'day': None, 'lease': None,
                     'cache': None, 'attempt_count': 0, 'last_attempt': None, 'last_started': None}
        expected = {'epoch', 'version', 'day', 'lease', 'cache', 'attempt_count', 'last_attempt', 'last_started'}
        if set(state) != expected or type(state['attempt_count']) is not int or not 0 <= state['attempt_count'] <= _MAX_ATTEMPTS:
            raise ValueError('Invalid catalog state')
        if state['last_started'] is not None and (type(state['last_started']) is not int or state['last_started'] < 0):
            raise ValueError('Invalid catalog attempt time')
        attempt = state['last_attempt']
        if attempt is not None and (not isinstance(attempt, dict) or set(attempt) != {'attempted_at', 'outcome'} or
                type(attempt['attempted_at']) is not int or attempt['attempted_at'] < 0 or
                attempt['outcome'] not in ('pending', 'refreshed', 'unavailable')):
            raise ValueError('Invalid catalog attempt')
        if state.get('version') != version:
            # Keep provider-wide quotas on key rotation, but never associate
            # the former key's cached IDs or status with the new key.
            state = {**state, 'version': version, 'lease': None, 'cache': None, 'last_attempt': None}
        if state.get('epoch') != self.epoch:
            # Restart/restore invalidates old data; retain retry accounting so
            # restarting cannot defeat the daily and cooldown bounds. A prior
            # success must not prevent a bounded refresh of the now-hidden cache;
            # retain failures so the last error is not concealed by a restart.
            last_attempt = state['last_attempt']
            if last_attempt is not None and last_attempt['outcome'] == 'refreshed':
                last_attempt = None
            state = {**state, 'epoch': self.epoch, 'lease': None, 'cache': None,
                     'last_attempt': last_attempt}
        return version, key, state

    def _save(self, db, provider, state):
        slot = self._state_slot(provider)
        db.execute('INSERT OR REPLACE INTO vault(provider,blob) VALUES(?,?)', (slot, self._encrypt(state, slot)))

    def claim(self, provider, day, *, ttl=25):
        self._state_slot(provider)
        if not _valid_day(day) or type(ttl) is not int or not 1 <= ttl <= 25:
            raise ValueError('Invalid schedule')
        now = int(self.clock())
        with closing(self._open()) as db:
            db.execute('BEGIN IMMEDIATE'); self._check()
            version, key, state = self._load(db, provider)
            previous = state['day'] if state is not None else None
            if previous is not None and not _valid_day(previous):
                raise ValueError('Invalid catalog day')
            if key is None or (previous is not None and day < previous):
                db.rollback(); return None
            last = state['last_attempt']
            last_started = state['last_started']
            if last_started is not None and (now < last_started or now - last_started < _COOLDOWN):
                db.rollback(); return None
            if previous == day and (state['attempt_count'] >= _MAX_ATTEMPTS or
                                    (last is not None and last['outcome'] == 'refreshed')):
                db.rollback(); return None
            lease = state['lease']
            if lease is not None:
                if (not isinstance(lease, dict) or set(lease) != {'nonce', 'started', 'expires'} or
                        type(lease['started']) is not int or type(lease['expires']) is not int):
                    raise ValueError('Invalid catalog lease')
                if now < lease['started'] or now < lease['expires']:
                    db.rollback(); return None
            nonce = secrets.token_hex(24)
            state['attempt_count'] = state['attempt_count'] + 1 if previous == day else 1
            state['day'] = day
            state['lease'] = {'nonce': nonce, 'started': now, 'expires': now + ttl}
            state['last_attempt'] = {'attempted_at': now, 'outcome': 'pending'}
            state['last_started'] = now
            self._save(db, provider, state)
            self._check(); db.commit()
        return Claim(provider, version, nonce, self.epoch, day, now, now + ttl, key)

    def finish(self, claim, ids):
        if not isinstance(claim, Claim) or claim.provider not in _SLOTS or claim.epoch != self.epoch:
            raise ValueError('Invalid claim')
        if not _valid_ids(ids, claim.api_key):
            raise ValueError('Invalid catalog')
        now = int(self.clock())
        with closing(self._open()) as db:
            db.execute('BEGIN IMMEDIATE'); self._check()
            version, key, state = self._load(db, claim.provider)
            expected = {'nonce': claim.nonce, 'started': claim.started, 'expires': claim.expires}
            if (key is None or version != claim.version or state['lease'] != expected or
                    state['day'] != claim.day or not claim.started <= now < claim.expires or
                    not hmac.compare_digest(key, claim.api_key)):
                db.rollback(); return False
            state['lease'] = None
            state['cache'] = {'updated_at': now, 'ids': sorted(set(ids))}
            state['last_attempt'] = {'attempted_at': claim.started, 'outcome': 'refreshed'}
            self._save(db, claim.provider, state)
            self._check(); db.commit(); return True

    def fail(self, claim):
        """Record a sanitized failure only for the still-current claim."""
        if not isinstance(claim, Claim) or claim.provider not in _SLOTS or claim.epoch != self.epoch:
            raise ValueError('Invalid claim')
        now = int(self.clock())
        with closing(self._open()) as db:
            db.execute('BEGIN IMMEDIATE'); self._check()
            version, key, state = self._load(db, claim.provider)
            expected = {'nonce': claim.nonce, 'started': claim.started, 'expires': claim.expires}
            if (key is None or version != claim.version or state['lease'] != expected or
                    state['day'] != claim.day or now < claim.started or
                    not hmac.compare_digest(key, claim.api_key)):
                db.rollback(); return False
            state['lease'] = None
            state['last_attempt'] = {'attempted_at': claim.started, 'outcome': 'unavailable'}
            self._save(db, claim.provider, state)
            self._check(); db.commit(); return True

    def attempt(self, provider):
        """Read safe attempt metadata; never expose raw errors or credentials."""
        self._state_slot(provider)
        with closing(self._open()) as db:
            db.execute('BEGIN'); self._check()
            _, key, state = self._load(db, provider)
            if key is None or state['last_attempt'] is None: return None
            last = state['last_attempt']
            # A pending attempt after a crash or timeout is never reported as success.
            outcome = 'unavailable' if last['outcome'] == 'pending' else last['outcome']
            self._check()
            return {'attempted_at': last['attempted_at'], 'outcome': outcome}

    def read(self, provider):
        self._state_slot(provider)
        with closing(self._open()) as db:
            db.execute('BEGIN'); self._check()
            _, key, state = self._load(db, provider)
            if key is None or state['cache'] is None: return None
            cache = state['cache']
            if (not isinstance(cache, dict) or set(cache) != {'updated_at', 'ids'} or
                    type(cache['updated_at']) is not int or not isinstance(cache['ids'], list) or
                    not _valid_ids(cache['ids'], key)):
                raise ValueError('Invalid catalog cache')
            self._check()
            return {'updated_at': cache['updated_at'], 'ids': list(cache['ids'])}
