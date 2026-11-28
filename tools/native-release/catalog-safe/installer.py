"""SYNTHETIC TEST ONLY: prepare five files under a marked disposable /tmp root.

Never installs to the host, invokes systemctl, or enables a service. Each file
is published atomically; an interruption leaves an explicit unreconciled state
which a subsequent run refuses. The caller must use a disposable test system.
"""
import hashlib
import os
import re
import secrets
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

_MARKER = b'synthetic-catalog-root-v1\n'
_ROOT_NAME = re.compile(r'cf-catalog-install-test-[A-Za-z0-9_-]{6,80}\Z')
_STAGE = '.cf-catalog-stage-'
_TEMPLATES = {
    'trigger.py': '0ac00c18fda4e00bcaa25f332185375327cabc9e23ec4c995b2955f0fe4eb348',
    '3dprinta-model-catalog-refresh.service': 'a13b116b94958a477df127fc713aa74c25db0d8a390d0f0af731cb4611f75ebc',
    '3dprinta-model-catalog-refresh.timer': 'b1b3f12f4fd1b3b124f476a2e959669c2c7818ada4df1e1a80410f2a97134a7f',
}
_TARGETS = (
    ('etc/3dprinta-portal', 'model-catalog-token', 0o600, 'token'),
    ('etc/3dprinta-portal', 'model-catalog-token.sha256', 0o644, 'digest'),
    ('usr/local/libexec', '3dprinta-model-catalog-trigger.py', 0o644, 'trigger.py'),
    ('etc/systemd/system', '3dprinta-model-catalog-refresh.service', 0o644, '3dprinta-model-catalog-refresh.service'),
    ('etc/systemd/system', '3dprinta-model-catalog-refresh.timer', 0o644, '3dprinta-model-catalog-refresh.timer'),
)


def _verified_dir(fd, *, private=False):
    info = os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or
            stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022)):
        raise ValueError('Invalid fixture directory')


def _open_dir(parent, name):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', name) or name in ('.', '..'):
        raise ValueError('Invalid directory')
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        _verified_dir(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_templates():
    root = Path(__file__).resolve(strict=True).parent
    result = {}
    for name, digest in _TEMPLATES.items():
        fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                raise ValueError('Invalid template')
            raw = os.read(fd, 65537)
        finally:
            os.close(fd)
        raw = raw.replace(b'\r\n', b'\n')
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Template review mismatch')
        result[name] = raw
    return result


def _publish(directory, name, mode, data):
    temporary = _STAGE + secrets.token_hex(16)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 mode, dir_fd=directory)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0: raise OSError('Fixture write failed')
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    # Hard-link creation fails if the target exists and publishes a complete,
    # already-fsynced inode atomically. Do not delete evidence on failure.
    os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    os.fsync(directory)
    os.unlink(temporary, dir_fd=directory)
    os.fsync(directory)


def install_fixture(root):
    if (sys.platform != 'linux' or os.geteuid() != 0 or
            os.environ.get('GITHUB_ACTIONS') != 'true' or
            os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
            os.environ.get('CATALOG_INSTALLER_SYNTHETIC') != '1'):
        raise ValueError('Requires disposable Linux root fixture')
    if not isinstance(root, str) or not os.path.isabs(root) or not _ROOT_NAME.fullmatch(os.path.basename(root)):
        raise ValueError('Invalid fixture root')
    parent = '/tmp'
    if os.path.realpath(parent) != parent:
        raise ValueError('Invalid temporary directory')
    if os.path.dirname(os.path.abspath(root)) != parent or os.path.realpath(root) != root:
        raise ValueError('Fixture must be a direct private temporary directory')
    templates = _read_templates()
    with ExitStack() as stack:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        stack.callback(os.close, root_fd)
        _verified_dir(root_fd, private=True)
        marker_fd = os.open('.synthetic-catalog-root', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
        stack.callback(os.close, marker_fd)
        info = os.fstat(marker_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or
                stat.S_IMODE(info.st_mode) & 0o077 or os.read(marker_fd, len(_MARKER) + 1) != _MARKER):
            raise ValueError('Invalid fixture marker')
        opened = {}
        for path, name, _, _ in _TARGETS:
            if path not in opened:
                fd = root_fd
                for component in path.split('/'):
                    fd = _open_dir(fd, component)
                    stack.callback(os.close, fd)
                opened[path] = fd
            directory = opened[path]
            if any(item.startswith(_STAGE) for item in os.listdir(directory)):
                raise ValueError('Unreconciled staged file')
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError('Existing or partial installation')
        token = secrets.token_urlsafe(32).encode('ascii')
        if not re.fullmatch(rb'[A-Za-z0-9_-]{43}', token):
            raise ValueError('Invalid generated token')
        values = {**templates, 'token': token, 'digest': hashlib.sha256(token).hexdigest().encode('ascii')}
        for path, name, mode, source in _TARGETS:
            _publish(opened[path], name, mode, values[source])


def main():
    if len(sys.argv) != 2: return 2
    try:
        install_fixture(sys.argv[1])
        return 0
    except Exception:
        # Never print token, path, provider values, or exception details.
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
