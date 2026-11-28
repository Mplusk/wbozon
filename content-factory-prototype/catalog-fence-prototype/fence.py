"""Synthetic two-SQLite fenced lease experiment. Never use with real keys.

All writers/readers must cooperate on the same persistent lock inode. A real
restore that replaces either DB outside this protocol, file ownership/ACL,
integrity/MAC, and safe secret handling are explicitly out of scope.
"""
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass

_VERSION=re.compile(r'[0-9a-f]{64}\Z')
_MODEL=re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,79}\Z')


@dataclass(frozen=True)
class Lease:
    version: str
    generation: int
    nonce: str
    started: int
    expires: int


class SyntheticFence:
    def __init__(self,root):
        if not isinstance(root,str) or not os.path.isabs(root): raise ValueError('Invalid fixture root')
        self.root=root
        self.vault=os.path.join(root,'vault.sqlite')
        self.state=os.path.join(root,'state.sqlite')
        self.lock=os.path.join(root,'fence.lock')

    @classmethod
    def create(cls,root):
        obj=cls(root)
        for path in (obj.vault,obj.state,obj.lock):
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            os.close(fd)
        with obj._connect(obj.vault) as db:
            db.execute('CREATE TABLE fake_vault(slot TEXT PRIMARY KEY,blob BLOB NOT NULL)')
        with obj._connect(obj.state) as db:
            db.execute('CREATE TABLE current(id INTEGER PRIMARY KEY CHECK(id=1),version TEXT,generation INTEGER NOT NULL,dirty INTEGER NOT NULL)')
            db.execute('CREATE TABLE leases(id INTEGER PRIMARY KEY CHECK(id=1),version TEXT NOT NULL,generation INTEGER NOT NULL,nonce TEXT NOT NULL,started INTEGER NOT NULL,expires INTEGER NOT NULL)')
            db.execute('CREATE TABLE cache(id INTEGER PRIMARY KEY CHECK(id=1),version TEXT NOT NULL,generation INTEGER NOT NULL,model TEXT NOT NULL)')
        return obj

    @contextmanager
    def _connect(self,path):
        with closing(sqlite3.connect(Path(path).as_uri()+'?mode=rw',uri=True,timeout=.5,isolation_level=None)) as db:
            yield db

    @contextmanager
    def _locked(self):
        fd=os.open(self.lock,os.O_RDWR|getattr(os,'O_NOFOLLOW',0))
        held=False
        try:
            deadline=time.monotonic()+2
            while True:
                try:
                    if os.name=='nt':
                        import msvcrt
                        os.lseek(fd,0,os.SEEK_SET); msvcrt.locking(fd,msvcrt.LK_NBLCK,1)
                    else:
                        import fcntl
                        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    held=True
                    break
                except (OSError,BlockingIOError):
                    if time.monotonic()>=deadline: raise TimeoutError('Fixture fence busy') from None
                    time.sleep(.01)
            yield
        finally:
            if held:
                if os.name=='nt':
                    import msvcrt
                    os.lseek(fd,0,os.SEEK_SET); msvcrt.locking(fd,msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(fd,fcntl.LOCK_UN)
            os.close(fd)

    def _sync(self):
        """Caller owns flock; recover from crash between vault and state DBs."""
        with self._connect(self.vault) as db:
            row=db.execute("SELECT blob FROM fake_vault WHERE slot='catalog'").fetchone()
        version=None if row is None else hashlib.sha256(bytes(row[0])).hexdigest()
        with self._connect(self.state) as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT version,generation,dirty FROM current WHERE id=1').fetchone()
            if old is not None and (type(old[1]) is not int or not 1<=old[1]<2**63-1 or old[2] not in (0,1)): raise ValueError('Invalid generation')
            if old is None or old[0]!=version or old[2]==1:
                # A dirty generation was durably invalidated *before* the
                # vault operation; rebinding must never resurrect its cache.
                generation=1 if old is None else old[1] if old[2]==1 else old[1]+1
                db.execute('INSERT OR REPLACE INTO current(id,version,generation,dirty) VALUES(1,?,?,0)',(version,generation))
                db.execute('DELETE FROM leases')
            else: generation=old[1]
            db.execute('COMMIT')
        return version,generation

    def current(self):
        with self._locked(): return self._sync()

    def rotate(self,expected,*,remove=False,after_invalidate=None,after_vault_commit=None):
        """CAS synthetic write; optional test-only hook may force process death."""
        if (not isinstance(expected,tuple) or len(expected)!=2 or
            (expected[0] is not None and (not isinstance(expected[0],str) or not _VERSION.fullmatch(expected[0]))) or
            type(expected[1]) is not int or not 1<=expected[1]<2**63-1): raise ValueError('Invalid version')
        with self._locked():
            current,generation=self._sync()
            if (current,generation)!=expected: return False
            # The generation bump commits before the vault mutation. If the
            # process dies at any later point, the old cache remains hidden.
            with self._connect(self.state) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('UPDATE current SET version=NULL,generation=?,dirty=1 WHERE id=1',(generation+1,))
                db.execute('DELETE FROM leases')
                db.execute('COMMIT')
            if after_invalidate is not None: after_invalidate()
            with self._connect(self.vault) as db:
                db.execute('BEGIN IMMEDIATE')
                if remove: db.execute("DELETE FROM fake_vault WHERE slot='catalog'")
                else:
                    # Synthetic ciphertext, contains no actual credential.
                    db.execute("INSERT OR REPLACE INTO fake_vault(slot,blob) VALUES('catalog',?)",(secrets.token_bytes(48),))
                db.execute('COMMIT')
            if after_vault_commit is not None: after_vault_commit()
            self._sync()
            return True

    def claim(self,expected,now,ttl=60):
        if (not isinstance(expected,tuple) or len(expected)!=2 or not isinstance(expected[0],str) or
            not _VERSION.fullmatch(expected[0]) or type(expected[1]) is not int): raise ValueError('Invalid version')
        if type(now) is not int or type(ttl) is not int or not 0<=now<2**40 or not 1<=ttl<=3600: raise ValueError('Invalid time')
        with self._locked():
            version,generation=self._sync()
            if (version,generation)!=expected: return None
            with self._connect(self.state) as db:
                db.execute('BEGIN IMMEDIATE')
                old=db.execute('SELECT started,expires FROM leases WHERE id=1').fetchone()
                if old is not None and (now<old[0] or now<old[1]): db.execute('ROLLBACK'); return None
                nonce=secrets.token_hex(24)
                db.execute('INSERT OR REPLACE INTO leases(id,version,generation,nonce,started,expires) VALUES(1,?,?,?,?,?)',
                           (version,generation,nonce,now,now+ttl))
                db.execute('COMMIT')
            return Lease(version,generation,nonce,now,now+ttl)

    def finish(self,lease,now,model):
        if not isinstance(lease,Lease) or type(now) is not int or not isinstance(model,str) or not _MODEL.fullmatch(model):
            raise ValueError('Invalid fixture input')
        with self._locked():
            version,generation=self._sync()
            with self._connect(self.state) as db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT version,generation,nonce,started,expires FROM leases WHERE id=1').fetchone()
                if (version!=lease.version or generation!=lease.generation or
                    row!=(lease.version,lease.generation,lease.nonce,lease.started,lease.expires) or
                    not lease.started<=now<lease.expires):
                    db.execute('ROLLBACK'); return False
                db.execute('INSERT OR REPLACE INTO cache(id,version,generation,model) VALUES(1,?,?,?)',(version,generation,model))
                db.execute('DELETE FROM leases WHERE id=1 AND nonce=?',(lease.nonce,))
                db.execute('COMMIT'); return True

    def snapshot(self):
        with self._locked():
            version,generation=self._sync()
            if version is None: return None
            with self._connect(self.state) as db:
                row=db.execute('SELECT model FROM cache WHERE id=1 AND version=? AND generation=?',(version,generation)).fetchone()
            return None if row is None else row[0]
