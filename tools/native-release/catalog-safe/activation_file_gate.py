"""Read-only catalog artifact verification; this never enables a timer.

The caller must independently verify release provenance, the deploy lock and
effective systemd state. Secret bytes are compared in memory and not returned.
"""
from contextlib import ExitStack
import hashlib
import hmac
import json
import os
import re
import stat

_TEMPLATES = {
    'trigger.py': '0ac00c18fda4e00bcaa25f332185375327cabc9e23ec4c995b2955f0fe4eb348',
    '3dprinta-model-catalog-refresh.service': 'b8211251620acc46d3d8d1468d363ef3cbecef6061e8452e3908476451a73cd7',
    '3dprinta-model-catalog-refresh.timer': '2edee21cb48a9d4be557adc6d741f7d347f8e2f8146d52e73677248c87a7626f',
}
_OUTPUTS = (
    ('etc/3dprinta-model-catalog', 'token', 0o600, 'token'),
    ('etc/3dprinta-model-catalog', 'token.sha256', 0o644, 'digest'),
    ('usr/local/libexec', '3dprinta-model-catalog-trigger.py', 0o644, 'trigger.py'),
    ('etc/systemd/system', '3dprinta-model-catalog-refresh.service', 0o644, '3dprinta-model-catalog-refresh.service'),
    ('etc/systemd/system', '3dprinta-model-catalog-refresh.timer', 0o644, '3dprinta-model-catalog-refresh.timer'),
)


def _directory(root, path, stack, owner):
    current = root
    for part in path.split('/'):
        if re.fullmatch(r'[A-Za-z0-9_.-]+', part) is None or part in ('.', '..'):
            raise ValueError('Invalid catalog directory')
        fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise ValueError('Untrusted catalog directory')
        current = fd
    return current


def _read(directory, name, mode, owner):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != owner or before.st_nlink != 1 or
                stat.S_IMODE(before.st_mode) != mode or before.st_size > 65536):
            raise ValueError('Untrusted catalog artifact')
        parts = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk: break
            parts.append(chunk); total += len(chunk)
            if total > 65536: raise ValueError('Catalog artifact too large')
        after = os.fstat(fd)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or
                (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)):
            raise ValueError('Catalog artifact changed during inspection')
        return b''.join(parts)
    finally: os.close(fd)


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result: raise ValueError('Duplicate installer journal field')
        result[name] = value
    return result


def verify(root_fd, *, owner, installer_sha256):
    if (type(owner) is not int or owner < 0 or not isinstance(installer_sha256, str) or
            re.fullmatch(r'[0-9a-f]{64}', installer_sha256) is None):
        raise ValueError('Reviewed installer pin required')
    root = os.fstat(root_fd)
    if not stat.S_ISDIR(root.st_mode) or root.st_uid != owner or root.st_mode & 0o022:
        raise ValueError('Untrusted synthetic or production root')
    with ExitStack() as stack:
        state = _directory(root_fd, 'var/lib/3dprinta-native-deployer', stack, owner)
        journal = _read(state, 'catalog-installer.journal', 0o600, owner)
        records = [json.loads(line, object_pairs_hook=_unique) for line in journal.splitlines()]
        if (len(records) != 2 or not isinstance(records[0], dict) or
                set(records[0]) != {'version', 'event', 'timestamp', 'files', 'templates', 'installer_sha256'} or
                records[0]['version'] != 1 or records[0]['event'] != 'started' or
                type(records[0]['timestamp']) is not int or records[0]['timestamp'] < 0 or
                records[0]['files'] != [directory + '/' + name for directory, name, _, _ in _OUTPUTS] or
                records[0]['templates'] != _TEMPLATES or records[0]['installer_sha256'] != installer_sha256 or
                records[1] != {'event': 'complete', 'version': 1}):
            raise ValueError('Installer journal is incomplete or unreviewed')
        values = {}
        for directory, name, mode, source in _OUTPUTS:
            parent = _directory(root_fd, directory, stack, owner)
            values[source] = _read(parent, name, mode, owner)
        if (re.fullmatch(rb'[A-Za-z0-9_-]{43}', values['token']) is None or
                re.fullmatch(rb'[0-9a-f]{64}', values['digest']) is None or
                not hmac.compare_digest(hashlib.sha256(values['token']).hexdigest().encode(), values['digest'])):
            raise ValueError('Catalog credential integrity check failed')
        for name, digest in _TEMPLATES.items():
            if hashlib.sha256(values[name]).hexdigest() != digest:
                raise ValueError('Catalog template digest differs')
