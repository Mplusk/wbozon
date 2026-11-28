"""Local lease prototype, independent of portal/vault and disabled by design.

`version` is an opaque digest of an encrypted vault record, never an API key.
Version changes here are synthetic. Production integration must fence vault
rotation and finish together; this database alone cannot make two DBs atomic.
"""
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass

PROVIDERS = frozenset(('openai', 'gemini'))
VERSION = re.compile(r'[0-9a-f]{64}\Z')
MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z')
MAX_IDS = 5000


def _provider(provider):
    if provider not in PROVIDERS: raise ValueError('Invalid provider')
    return provider


def _version(version):
    if not isinstance(version,str) or not VERSION.fullmatch(version): raise ValueError('Invalid version')
    return version


def _time(now):
    if type(now) is not int or not 0 <= now < 2**40: raise ValueError('Invalid clock')
    return now


def _models(ids, secret):
    # Secret is transient and only used to reject reflected full credentials.
    # This is not a guarantee against arbitrary fragments or transformations.
    if not isinstance(secret,str) or len(secret)<8 or len(secret)>2048: raise ValueError('Invalid secret')
    if not isinstance(ids,list) or len(ids)>MAX_IDS: raise ValueError('Invalid models')
    for item in ids:
        if (not isinstance(item,str) or not MODEL.fullmatch(item) or
                secret.lower() in item.lower() or re.search(r'sk-|aiza',item,re.IGNORECASE)):
            raise ValueError('Invalid models')
    payload=json.dumps(sorted(set(ids)),separators=(',',':'))
    if len(payload.encode('utf-8'))>512*1024: raise ValueError('Invalid models')
    return payload


@dataclass(frozen=True)
class Lease:
    provider: str
    version: str
    generation: int
    nonce: str
    started: int
    expires: int


class CatalogLease:
    def __init__(self,path):
        if not isinstance(path,str) or not os.path.isabs(path): raise ValueError('Invalid state path')
        if not os.path.isfile(path) or os.path.islink(path): raise ValueError('Invalid state file')
        self.path=path

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(Path(self.path).as_uri()+'?mode=rw',uri=True,timeout=.5,isolation_level=None)) as db:
            yield db

    @classmethod
    def create(cls,path):
        if not isinstance(path,str) or not os.path.isabs(path): raise ValueError('Invalid state path')
        fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,'O_NOFOLLOW',0),0o600)
        os.close(fd)
        obj=cls(path)
        with obj._db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE versions(provider TEXT PRIMARY KEY, version TEXT, generation INTEGER NOT NULL)')
            db.execute('CREATE TABLE leases(provider TEXT PRIMARY KEY, version TEXT NOT NULL, generation INTEGER NOT NULL, nonce TEXT NOT NULL, started INTEGER NOT NULL, expires INTEGER NOT NULL)')
            db.execute('CREATE TABLE cache(provider TEXT PRIMARY KEY, version TEXT NOT NULL, generation INTEGER NOT NULL, updated INTEGER NOT NULL, ids TEXT NOT NULL)')
            db.execute('PRAGMA user_version=1')
            db.execute('COMMIT')
        return obj

    def set_version(self, provider, version):
        """Synthetic rotation/removal; production requires shared vault fence."""
        _provider(provider)
        if version is not None: _version(version)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT version,generation FROM versions WHERE provider=?',(provider,)).fetchone()
            if old is not None and (type(old[1]) is not int or not 1<=old[1]<2**63-1):
                raise ValueError('Invalid generation')
            if old is None or old[0]!=version:
                generation=1 if old is None else old[1]+1
                db.execute('INSERT OR REPLACE INTO versions(provider,version,generation) VALUES(?,?,?)',(provider,version,generation))
                db.execute('DELETE FROM leases WHERE provider=?',(provider,))
            else:
                generation=old[1]
            db.execute('COMMIT')
            return generation

    def claim(self,provider,version,now,ttl=600):
        _provider(provider); _version(version); _time(now)
        if type(ttl) is not int or not 1<=ttl<=3600: raise ValueError('Invalid duration')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT version,generation FROM versions WHERE provider=?',(provider,)).fetchone()
            if current is None or current[0]!=version:
                db.execute('ROLLBACK'); return None
            generation=current[1]
            if type(generation) is not int or not 1<=generation<2**63: raise ValueError('Invalid generation')
            row=db.execute('SELECT started,expires FROM leases WHERE provider=?',(provider,)).fetchone()
            if row is not None and (now<row[0] or now<row[1]):
                db.execute('ROLLBACK'); return None
            nonce=secrets.token_hex(24)
            db.execute('INSERT OR REPLACE INTO leases(provider,version,generation,nonce,started,expires) VALUES(?,?,?,?,?,?)',
                       (provider,version,generation,nonce,now,now+ttl))
            db.execute('COMMIT')
            return Lease(provider,version,generation,nonce,now,now+ttl)

    def finish(self,lease,now,ids,*,secret):
        if not isinstance(lease,Lease): raise ValueError('Invalid lease')
        _provider(lease.provider); _version(lease.version); _time(now)
        payload=_models(ids,secret)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT version,generation FROM versions WHERE provider=?',(lease.provider,)).fetchone()
            row=db.execute('SELECT version,generation,nonce,started,expires FROM leases WHERE provider=?',(lease.provider,)).fetchone()
            if (current!=(lease.version,lease.generation) or row!=(lease.version,lease.generation,lease.nonce,lease.started,lease.expires)
                    or not lease.started<=now<lease.expires):
                db.execute('ROLLBACK'); return False
            db.execute('INSERT OR REPLACE INTO cache(provider,version,generation,updated,ids) VALUES(?,?,?,?,?)',
                       (lease.provider,lease.version,lease.generation,now,payload))
            db.execute('DELETE FROM leases WHERE provider=? AND nonce=?',(lease.provider,lease.nonce))
            db.execute('COMMIT')
            return True

    def snapshot(self,provider,version):
        _provider(provider); _version(version)
        with self._db() as db:
            db.execute('BEGIN')
            row=db.execute('SELECT c.updated,c.ids FROM cache c JOIN versions v ON v.provider=c.provider AND v.version=c.version AND v.generation=c.generation WHERE c.provider=? AND c.version=?',(provider,version)).fetchone()
            db.execute('COMMIT')
        return None if row is None else {'updated_at':row[0],'ids':json.loads(row[1])}
