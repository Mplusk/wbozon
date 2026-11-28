"""Synthetic-only controller transaction candidate. Never run on a real host.

The pins and paths are fixture values, not a release/provenance assertion.
Partial operations deliberately require out-of-band reconciliation.
"""
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack

MARKER = b'controller-bootstrap-synthetic-v1\n'
NAMES = ('controller-a.py', 'controller-b.py', 'controller-c.py')
OLD = tuple(('fixture-old-' + str(i) + '\n').encode() for i in range(3))
NEW = tuple(('fixture-new-' + str(i) + '\n').encode() for i in range(3))
OLD_HASH = tuple(hashlib.sha256(x).digest() for x in OLD)
NEW_HASH = tuple(hashlib.sha256(x).digest() for x in NEW)
JOURNAL = 'controller-bootstrap.journal'

def _fixture_parent(path):
    """Select only a disposable test root, never production controller paths."""
    if re.fullmatch(r'/tmp/cf-bootstrap-test-[A-Za-z0-9_-]{6,80}', path):
        return '/tmp'
    if (os.environ.get('CATALOG_REBOOT_QEMU') == '1' and
            re.fullmatch(r'/var/lib/cf-reboot-bootstrap/cf-bootstrap-test-[A-Za-z0-9_-]{6,80}', path)):
        from pathlib import Path
        if (Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() ==
                'cfe2026b-11aa-4c19-9ddd-001122334455' and
                Path('/etc/cf-reboot-fixture-only').read_text() == 'disposable-qemu-only\n'):
            return '/var/lib/cf-reboot-bootstrap'
    raise ValueError('synthetic-only fixture path')


def _dir(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    s = os.fstat(fd)
    if s.st_uid != 0 or stat.S_IMODE(s.st_mode) & 0o022:
        os.close(fd)
        raise ValueError('untrusted directory')
    return fd

def _read(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        s = os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_nlink != 1 or stat.S_IMODE(s.st_mode) != 0o600 or s.st_size > 65536:
            raise ValueError('untrusted file')
        data = b''
        while len(data) <= 65536:
            part = os.read(fd, 65537 - len(data))
            if not part:
                return data, (s.st_dev, s.st_ino)
            data += part
        raise ValueError('oversized')
    finally:
        os.close(fd)

def _absent(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError('pending or replay')

def _write(parent, name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError('short write')
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)

def install_fixture(path, fail_after=None):
    if (os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true' or
        os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
        os.environ.get('CATALOG_BOOTSTRAP_SYNTHETIC') != '1'):
        raise ValueError('synthetic-only guard')
    with ExitStack() as stack:
        parent = _fixture_parent(path)
        tmp = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        stack.callback(os.close, tmp)
        if parent != '/tmp' and (os.fstat(tmp).st_uid != 0 or stat.S_IMODE(os.fstat(tmp).st_mode) != 0o700):
            raise ValueError('untrusted synthetic parent')
        root = _dir(tmp, path.rsplit('/', 1)[1]); stack.callback(os.close, root)
        marker, _ = _read(root, '.synthetic-controller-root')
        if marker != MARKER or stat.S_IMODE(os.fstat(root).st_mode) != 0o700:
            raise ValueError('invalid fixture')
        state = _dir(root, 'state'); stack.callback(os.close, state)
        target = _dir(root, 'installed'); stack.callback(os.close, target)
        stage = _dir(root, 'approved-stage'); stack.callback(os.close, stage)
        lock = os.open('deploy.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
        stack.callback(os.close, lock)
        ls = os.fstat(lock)
        if not stat.S_ISREG(ls.st_mode) or ls.st_uid != 0 or ls.st_nlink != 1 or stat.S_IMODE(ls.st_mode) != 0o600:
            raise ValueError('invalid lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ps = os.stat('deploy.lock', dir_fd=state, follow_symlinks=False)
        if (ps.st_dev, ps.st_ino) != (ls.st_dev, ls.st_ino):
            raise ValueError('changed lock')
        for name in ('pending.json', 'market_hold', 'restore.pending', 'catalog-installer.journal', JOURNAL):
            _absent(state, name)
        old_ids = []
        source = []
        for i, name in enumerate(NAMES):
            old, identity = _read(target, name)
            new, _ = _read(stage, name)
            if hashlib.sha256(old).digest() != OLD_HASH[i] or hashlib.sha256(new).digest() != NEW_HASH[i]:
                raise ValueError('unexpected bytes')
            old_ids.append(identity); source.append(new)
            _absent(target, '.candidate-' + name)
        _write(state, JOURNAL, (json.dumps({'event': 'intent', 'version': 1}) + '\n').encode())
        os.fsync(state)
        for i, name in enumerate(NAMES):
            _write(target, '.candidate-' + name, source[i])
        os.fsync(target)
        for i, name in enumerate(NAMES):
            old, identity = _read(target, name)
            if identity != old_ids[i] or hashlib.sha256(old).digest() != OLD_HASH[i]:
                raise ValueError('compare-and-swap failed')
            os.replace('.candidate-' + name, name, src_dir_fd=target, dst_dir_fd=target)
            os.fsync(target)
            if fail_after == i + 1:
                raise RuntimeError('synthetic interruption')
        for i, name in enumerate(NAMES):
            if hashlib.sha256(_read(target, name)[0]).digest() != NEW_HASH[i]:
                raise ValueError('verification failed')
        journal = os.open(JOURNAL, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
        try:
            os.write(journal, b'{"event":"complete","version":1}\n'); os.fsync(journal)
        finally:
            os.close(journal)
        os.fsync(state)

def rollback_fixture(path, fail_after=None):
    """Rollback synthetic interruption only; does not establish admission closure.

    This is not a production recovery executor: all inputs and predecessor
    bytes are hardcoded test data; no real controller or systemd is touched.
    The harness alone must provide a closed disposable test environment.
    """
    if (os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true' or
        os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
        os.environ.get('CATALOG_BOOTSTRAP_SYNTHETIC') != '1'):
        raise ValueError('synthetic-only guard')
    with ExitStack() as stack:
        parent = _fixture_parent(path)
        tmp = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        stack.callback(os.close, tmp)
        if parent != '/tmp' and (os.fstat(tmp).st_uid != 0 or stat.S_IMODE(os.fstat(tmp).st_mode) != 0o700):
            raise ValueError('untrusted synthetic parent')
        root = _dir(tmp, path.rsplit('/', 1)[1]); stack.callback(os.close, root)
        if (_read(root, '.synthetic-controller-root')[0] != MARKER or
                stat.S_IMODE(os.fstat(root).st_mode) != 0o700):
            raise ValueError('invalid fixture')
        state = _dir(root, 'state'); stack.callback(os.close, state)
        target = _dir(root, 'installed'); stack.callback(os.close, target)
        lock = os.open('deploy.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or
                stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError('invalid lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        observed = os.stat('deploy.lock', dir_fd=state, follow_symlinks=False)
        if (observed.st_dev, observed.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError('changed lock')
        expected = (json.dumps({'event': 'intent', 'version': 1}) + '\n').encode()
        if _read(state, JOURNAL)[0] != expected:
            raise ValueError('unknown or completed transition')
        for name in ('pending.json', 'market_hold', 'restore.pending', 'catalog-installer.journal'):
            _absent(state, name)
        # Validate the complete state before the first write. Unknown bytes,
        # symlinks or incomplete stage files fail closed rather than guessing.
        current = []
        for i, name in enumerate(NAMES):
            raw, _ = _read(target, name)
            if raw not in (OLD[i], NEW[i]): raise ValueError('unknown installed file')
            current.append(raw)
            for prefix, allowed in (('.candidate-', NEW[i]), ('.rollback-', OLD[i])):
                try:
                    staged, _ = _read(target, prefix + name)
                except FileNotFoundError:
                    continue
                if staged != allowed: raise ValueError('unknown staged file')
        # Reverse order maintains an old/new prefix invariant if power fails.
        # The fixed fixture OLD bytes represent an independently staged backup.
        count = 0
        for i in reversed(range(len(NAMES))):
            name = NAMES[i]
            if current[i] == OLD[i]: continue
            temp = '.rollback-' + name
            try:
                previous, _ = _read(target, temp)
                if previous != OLD[i]: raise ValueError('invalid rollback file')
            except FileNotFoundError:
                _write(target, temp, OLD[i]); os.fsync(target)
            # In this isolated fixture, no independent writer is admitted.
            # Real filesystem CAS and runtime closure are NOT proved here.
            if _read(target, name)[0] != NEW[i]: raise ValueError('changed during rollback')
            os.replace(temp, name, src_dir_fd=target, dst_dir_fd=target)
            os.fsync(target)
            count += 1
            if fail_after == count: raise RuntimeError('synthetic rollback interruption')
        for i, name in enumerate(NAMES):
            if _read(target, name)[0] != OLD[i]: raise ValueError('rollback verification failed')
        # Do not remove staged files until the old generation is fully verified.
        for i, name in enumerate(NAMES):
            for prefix, allowed in (('.candidate-', NEW[i]), ('.rollback-', OLD[i])):
                try:
                    staged, _ = _read(target, prefix + name)
                except FileNotFoundError:
                    continue
                if staged != allowed: raise ValueError('unknown staged file')
                os.unlink(prefix + name, dir_fd=target)
        os.fsync(target)
        journal = os.open(JOURNAL, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
        try:
            os.write(journal, b'{"event":"rolled_back","version":1}\n'); os.fsync(journal)
        finally:
            os.close(journal)
        os.fsync(state)
