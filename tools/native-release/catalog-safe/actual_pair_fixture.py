"""Synthetic-only transition using the actual reviewed old/new module bytes.

Never run against a server. A marker stands in for admission closure; no real
socket, systemd job, provenance, production lock or recovery is established.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat

NAMES = ('restore_controller.py', 'cd.py')
OLD_HASH = ('47540d6493787c1f30c15fab0011e126bd4ef9ea1de5c77e668cdda3286f7f03',
            'a3c9c87463bbe8e09263832713bc1ff9e8029221faa7737cd470232d63190cd8')
NEW_HASH = ('2e09457de753d740eef2ae1fa74c6e6e3b2123cbfc63333121b00e93a07e648c',
            'eb64ea300f030dad4f1daefb4fe88c4ef51bb14eef19914926ee2153d728c18b')
MARKER = b'synthetic-actual-pair-v1\n'


def _root(path):
    if (os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true' or
            os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
            os.environ.get('CF_ACTUAL_PAIR_SYNTHETIC') != '1'):
        raise ValueError('Disposable synthetic fixture required')
    root = Path(path)
    temporary = re.fullmatch(r'/tmp/cf-actual-pair-[A-Za-z0-9_-]{6,80}', str(root)) is not None
    vm_root = (os.environ.get('CF_ACTUAL_PAIR_QEMU') == '1' and
               re.fullmatch(r'/var/lib/cf-actual-pair-reboot/cf-actual-pair-[A-Za-z0-9_-]{6,80}', str(root)) is not None)
    if vm_root:
        parent = root.parent.lstat()
        vm_root = (not root.parent.is_symlink() and stat.S_ISDIR(parent.st_mode) and parent.st_uid == 0 and
                   stat.S_IMODE(parent.st_mode) == 0o700 and
                   Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() ==
                   'cfe2026b-11aa-4c19-9ddd-001122334455' and
                   Path('/etc/cf-reboot-fixture-only').read_text() == 'disposable-qemu-only\n')
    if not (temporary or vm_root): raise ValueError('Synthetic fixture path required')
    st = root.lstat()
    if root.is_symlink() or not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
        raise ValueError('Untrusted synthetic fixture')
    if _read(root / '.synthetic-root') != MARKER or _read(root / 'closed') != b'closed\n':
        raise ValueError('Synthetic admission marker missing')
    return root


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or
                stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > 1024 * 1024):
            raise ValueError('Invalid synthetic file')
        chunks = []
        while True:
            part = os.read(fd, 65536)
            if not part: break
            chunks.append(part)
        return b''.join(chunks)
    finally: os.close(fd)


def _sha(data): return hashlib.sha256(data).hexdigest()


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try: os.fsync(fd)
    finally: os.close(fd)


def _write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        remaining = memoryview(data)
        while remaining:
            count = os.write(fd, remaining)
            if count <= 0: raise OSError('Synthetic write failed')
            remaining = remaining[count:]
        os.fsync(fd)
    finally: os.close(fd)


def _hold(root):
    path = root / 'state' / 'deploy.lock'
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    st = os.fstat(fd)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or
            stat.S_IMODE(st.st_mode) != 0o600):
        os.close(fd); raise ValueError('Invalid synthetic lock')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = path.lstat()
        if (st.st_dev, st.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError('Synthetic lock changed')
        return fd
    except BaseException:
        os.close(fd); raise


def _state(root):
    values = [_sha(_read(root / 'installed' / name)) for name in NAMES]
    allowed = ((OLD_HASH[0], OLD_HASH[1]), (NEW_HASH[0], OLD_HASH[1]),
               (NEW_HASH[0], NEW_HASH[1]))
    if tuple(values) not in allowed: raise ValueError('Unrecognized synthetic controller pair')
    return tuple(values)


def transition(path, fail_after=None):
    root = _root(path)
    lock = _hold(root)
    try:
        if _state(root) != OLD_HASH: raise ValueError('Synthetic predecessor differs')
        journal = root / 'state' / 'transition.json'
        if journal.exists() or journal.is_symlink(): raise ValueError('Synthetic transition already pending')
        for i, name in enumerate(NAMES):
            if _sha(_read(root / 'old' / name)) != OLD_HASH[i] or _sha(_read(root / 'new' / name)) != NEW_HASH[i]:
                raise ValueError('Synthetic source differs from pinned version')
        _write(journal, (json.dumps({'version': 1, 'event': 'intent'}) + '\n').encode())
        _sync(journal.parent)
        for i, name in enumerate(NAMES):
            target = root / 'installed' / name
            if _sha(_read(target)) != OLD_HASH[i]: raise ValueError('Synthetic target changed')
            temporary = root / 'installed' / ('.new-' + name)
            _write(temporary, _read(root / 'new' / name))
            os.replace(temporary, target)
            _sync(target.parent)
            _state(root)
            if fail_after == i + 1: raise RuntimeError('Synthetic interruption')
        _write(root / 'state' / 'complete', b'complete\n')
        _sync(root / 'state')
    finally: os.close(lock)


def rollback(path, fail_after=None):
    root = _root(path)
    lock = _hold(root)
    try:
        expected = (json.dumps({'version': 1, 'event': 'intent'}) + '\n').encode()
        if _read(root / 'state' / 'transition.json') != expected: raise ValueError('Unknown synthetic journal')
        if (root / 'state' / 'complete').exists(): raise ValueError('Completed synthetic transition')
        pair = _state(root)
        for i, name in enumerate(NAMES):
            if _sha(_read(root / 'old' / name)) != OLD_HASH[i]: raise ValueError('Synthetic rollback source differs')
        count = 0
        for i in reversed(range(len(NAMES))):
            if pair[i] == OLD_HASH[i]: continue
            target = root / 'installed' / NAMES[i]
            temporary = root / 'installed' / ('.old-' + NAMES[i])
            _write(temporary, _read(root / 'old' / NAMES[i]))
            os.replace(temporary, target)
            _sync(target.parent)
            pair = _state(root)
            count += 1
            if fail_after == count: raise RuntimeError('Synthetic rollback interruption')
        if _state(root) != OLD_HASH: raise ValueError('Synthetic rollback incomplete')
        _write(root / 'state' / 'rolled-back', b'rolled-back\n')
        _sync(root / 'state')
    finally: os.close(lock)
