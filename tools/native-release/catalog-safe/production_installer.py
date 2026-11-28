"""REVIEW CANDIDATE: install inert catalog artifacts, never activate systemd.

The five destinations and deploy lock are fixed. Interrupted or repeated
operations require manual reconciliation. Do not run without independent
review, a verified release, and isolated testing of this exact source.
"""
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
import types
from contextlib import ExitStack
from pathlib import Path

_JOURNAL = 'catalog-installer.journal'
# Must remain false until exact-release/provenance and effective-systemd gates
# are implemented, independently reviewed and validated on disposable fixtures.
PRODUCTION_GATES_IMPLEMENTED = False
_STAGE = '.cf-catalog-stage-'
_NAME = re.compile(r'cf-catalog-prod-test-[A-Za-z0-9_-]{6,80}\Z')
_MARKER = b'synthetic-catalog-production-installer-test-v1\n'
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
_UNIT_NAMES = (_OUTPUTS[3][1], _OUTPUTS[4][1],
               '3dprinta-model-catalog.service', '3dprinta-model-catalog.timer')
_HELPER_PINS = {
    'controller_source_gate.py': '8f9b7917b7e266ba263d10db1b35ac9f3fa811592e90a1a1bc4f24ecf6c37d6b',
    'release_gate.py': '2e87e55f21cbd9c0562917727c40237f97e1a74379598a012368162d53832ee5',
    'systemd_gate.py': '3a1d38af11c101280d6febc3f12993af7a41e29cf95bf4623ace47c811aa241d',
}
_REVIEWED_INVENTORY = '936b9dbf08faf800f787d35217b67368c16a0fd74ac0eefb3268752c6d3954fe'
_SYSTEMD_SEARCH = (
    'etc/systemd/system.control', 'run/systemd/system.control',
    'run/systemd/transient', 'run/systemd/generator.early',
    'etc/systemd/system.attached', 'run/systemd/system.attached',
    'run/systemd/generator', 'run/systemd/generator.late',
    'usr/local/lib/systemd/system',
)


def _dir(parent, name, *, private=False):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', name) or name in ('.', '..'):
        raise ValueError('Invalid directory')
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or
                stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022)):
            raise ValueError('Untrusted directory')
        return fd
    except BaseException:
        os.close(fd); raise


def _walk(root, path, stack, *, private=False):
    current = root
    for index, part in enumerate(path.split('/')):
        current = _dir(current, part, private=private and index == len(path.split('/')) - 1)
        stack.callback(os.close, current)
    return current


def _absent(directory, name):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError('Existing or ambiguous installation')


def _optional_walk(root, path, stack):
    try:
        return _walk(root, path, stack)
    except FileNotFoundError:
        return None


def _dropin_names():
    names = {'service.d', 'timer.d'}
    for unit in _UNIT_NAMES:
        base, unit_type = unit.rsplit('.', 1)
        names.add(unit + '.d')
        for index, character in enumerate(base):
            if character == '-':
                names.add(base[:index + 1] + '.' + unit_type + '.d')
    return names


def _link_references_unit(root, parent_path, target):
    """Resolve a wants/requires link inside root without escaping the root fd.

    Missing targets are acceptable only after inspecting every component: a
    future matching unit name is rejected even when the symlink is dangling.
    Unknown, cyclic or excessively complex paths fail closed.
    """
    if not isinstance(target, str) or not target or len(target) > 4096:
        raise ValueError('Invalid systemd dependency target')
    current = [] if target.startswith('/') else parent_path.split('/')
    pending = target.split('/')
    hops = steps = 0
    while pending:
        steps += 1
        if steps > 512: raise ValueError('Systemd dependency path too complex')
        component = pending.pop(0)
        if component in ('', '.'):
            continue
        if component == '..':
            if current: current.pop()
            continue
        if component in _UNIT_NAMES:
            return True
        with ExitStack() as nested:
            directory = root
            for part in current:
                directory = _dir(directory, part)
                nested.callback(os.close, directory)
            try:
                info = os.stat(component, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                # No existing alias can redirect an absent path component.
                return False
            if stat.S_ISLNK(info.st_mode):
                hops += 1
                if hops > 40: raise ValueError('Systemd dependency symlink loop')
                link = os.readlink(component, dir_fd=directory)
                if not link or len(link) > 4096: raise ValueError('Invalid dependency symlink')
                if link.startswith('/'):
                    current = []
                pending = link.split('/') + pending
            else:
                if pending and not stat.S_ISDIR(info.st_mode):
                    return False
                current.append(component)
    return False


def _systemd_preflight(root, etc_systemd, stack):
    """Refuse pre-existing copies or enablement; never invoke systemctl."""
    runtime = _walk(root, 'run/systemd/system', stack)
    vendor = _walk(root, 'usr/lib/systemd/system', stack)
    directories = [(etc_systemd, 'etc/systemd/system'), (runtime, 'run/systemd/system'),
                   (vendor, 'usr/lib/systemd/system')]
    for path in _SYSTEMD_SEARCH:
        directory = _optional_walk(root, path, stack)
        if directory is not None:
            directories.append((directory, path))
    for directory, directory_path in directories:
        for name in _UNIT_NAMES:
            _absent(directory, name)
        # Type-wide and every dash-prefix drop-in may affect the units. No
        # reviewed pins are available, so refuse files, dirs and symlinks.
        for name in _dropin_names():
            _absent(directory, name)
        for entry in os.listdir(directory):
            info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(entry, dir_fd=directory)
                if _link_references_unit(root, directory_path, target):
                    raise ValueError('Unexpected top-level catalogue alias')
    # Linux systems with /lib -> usr/lib are covered by vendor above; reject
    # other layouts until their systemd search paths have been reviewed.
    try:
        lib = os.stat('lib', dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        raise ValueError('Unreviewed systemd search path') from None
    if not stat.S_ISLNK(lib.st_mode) or os.readlink('lib', dir_fd=root) != 'usr/lib':
        raise ValueError('Unreviewed systemd search path')
    for directory, directory_path in directories:
        for name in os.listdir(directory):
            if not name.endswith(('.wants', '.requires')):
                continue
            child = _dir(directory, name)
            stack.callback(os.close, child)
            for target in _UNIT_NAMES:
                _absent(child, target)
            for entry in os.listdir(child):
                info = os.stat(entry, dir_fd=child, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    target = os.readlink(entry, dir_fd=child)
                    if _link_references_unit(root, directory_path + '/' + name, target):
                        raise ValueError('Unexpected catalogue dependency alias')


def _templates():
    result = {}
    root = Path(__file__).resolve(strict=True).parent
    for name, expected in _TEMPLATES.items():
        fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 65536:
                raise ValueError('Invalid source template')
            raw = os.read(fd, 65537).replace(b'\r\n', b'\n')
        finally:
            os.close(fd)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('Template pin mismatch')
        result[name] = raw
    return result


def _write(fd, data):
    remaining = memoryview(data)
    while remaining:
        count = os.write(fd, remaining)
        if count <= 0: raise OSError('Write failed')
        remaining = remaining[count:]
    os.fsync(fd)


def _publish(directory, name, mode, data):
    tmp = _STAGE + secrets.token_hex(16)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 mode, dir_fd=directory)
    try:
        os.fchmod(fd, mode)
        _write(fd, data)
    finally:
        os.close(fd)
    # Link is an atomic no-overwrite publication. A crash before unlink leaves
    # evidence which causes preflight to reject every subsequent attempt.
    os.link(tmp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    os.fsync(directory)
    os.unlink(tmp, dir_fd=directory)
    os.fsync(directory)


def _execute(root_fd, templates, *, release_preflight=None):
    import fcntl
    root_info = os.fstat(root_fd)
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 0 or root_info.st_mode & 0o022:
        raise ValueError('Untrusted root')
    with ExitStack() as stack:
        state = _walk(root_fd, 'var/lib/3dprinta-native-deployer', stack, private=True)
        lock = os.open('deploy.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
        stack.callback(os.close, lock)
        fst = os.fstat(lock); lst = os.stat('deploy.lock', dir_fd=state, follow_symlinks=False)
        if (not stat.S_ISREG(fst.st_mode) or fst.st_uid != 0 or fst.st_nlink != 1 or
                stat.S_IMODE(fst.st_mode) != 0o600 or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino)):
            raise ValueError('Untrusted deployment lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        after = os.stat('deploy.lock', dir_fd=state, follow_symlinks=False)
        if (not stat.S_ISREG(after.st_mode) or after.st_uid != 0 or after.st_nlink != 1 or
                stat.S_IMODE(after.st_mode) != 0o600 or
                (fst.st_dev, fst.st_ino) != (after.st_dev, after.st_ino)):
            raise ValueError('Deployment lock changed after acquisition')
        for name in ('pending.json', _JOURNAL): _absent(state, name)
        app_root = _walk(root_fd, 'opt/3dprinta-portal', stack)
        _absent(app_root, '.market-cutover-pending')
        etc = _walk(root_fd, 'etc', stack)
        libexec = _walk(root_fd, 'usr/local/libexec', stack)
        systemd = _walk(root_fd, 'etc/systemd/system', stack)
        _systemd_preflight(root_fd, systemd, stack)
        _absent(etc, '3dprinta-model-catalog')
        for directory, name in ((libexec, _OUTPUTS[2][1]), (systemd, _OUTPUTS[3][1]), (systemd, _OUTPUTS[4][1])):
            _absent(directory, name)
        for directory in (libexec, systemd, state):
            if any(item.startswith(_STAGE) for item in os.listdir(directory)):
                raise ValueError('Unreconciled staged file')
        # Testable hook: a reviewed release gate must run under this same lock
        # before any journal or output is written. Production is still disabled
        # until the complete preflight and activation transaction are wired.
        if release_preflight is not None:
            if not callable(release_preflight): raise ValueError('Invalid release preflight')
            release_preflight(lock)
        journal = os.open(_JOURNAL, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=state)
        stack.callback(os.close, journal)
        os.fchmod(journal, 0o600)
        metadata = {'version': 1, 'event': 'started', 'timestamp': int(time.time()),
                    'files': [p + '/' + n for p, n, _, _ in _OUTPUTS], 'templates': _TEMPLATES,
                    'installer_sha256': hashlib.sha256(Path(__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest()}
        _write(journal, (json.dumps(metadata, sort_keys=True, separators=(',', ':')) + '\n').encode())
        os.fsync(state)
        os.mkdir('3dprinta-model-catalog', mode=0o755, dir_fd=etc)
        cred = _dir(etc, '3dprinta-model-catalog')
        stack.callback(os.close, cred)
        os.fchmod(cred, 0o755); os.fsync(etc)
        token = secrets.token_urlsafe(32).encode('ascii')
        if not re.fullmatch(rb'[A-Za-z0-9_-]{43}', token): raise ValueError('Invalid token')
        data = {**templates, 'token': token, 'digest': hashlib.sha256(token).hexdigest().encode('ascii')}
        targets = (cred, cred, libexec, systemd, systemd)
        for directory, (_, name, mode, source) in zip(targets, _OUTPUTS):
            _publish(directory, name, mode, data[source])
        _write(journal, b'{"event":"complete","version":1}\n')
        os.fsync(state)


def install_fixture(root, *, release_preflight=None):
    """Test-only redirection; accepts no live host paths."""
    if (sys.platform != 'linux' or os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true' or
            os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or os.environ.get('CATALOG_INSTALLER_SYNTHETIC') != '1'):
        raise ValueError('Requires disposable Linux fixture')
    if (not isinstance(root, str) or not os.path.isabs(root) or not _NAME.fullmatch(os.path.basename(root)) or
            os.path.realpath('/tmp') != '/tmp' or os.path.dirname(os.path.abspath(root)) != '/tmp' or os.path.realpath(root) != root):
        raise ValueError('Invalid synthetic root')
    with ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700: raise ValueError('Invalid synthetic root')
        marker = os.open('.synthetic-catalog-root', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        stack.callback(os.close, marker)
        st = os.fstat(marker)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or st.st_mode & 0o077 or
                os.read(marker, len(_MARKER) + 1) != _MARKER): raise ValueError('Invalid synthetic marker')
        _execute(fd, _templates(), release_preflight=release_preflight)


def _trusted_source():
    path = os.path.abspath(__file__)
    if os.path.realpath(path) != path:
        raise ValueError('Untrusted installer path')
    cursor = path
    first = True
    while True:
        info = os.lstat(cursor)
        if (info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode) or
                (first and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)) or
                (not first and not stat.S_ISDIR(info.st_mode))):
            raise ValueError('Untrusted installer source')
        if cursor == '/': break
        first = False
        cursor = os.path.dirname(cursor)


def _trusted_directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts: raise ValueError('Untrusted controller directory')
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or
                info.st_uid != 0 or info.st_mode & 0o022):
            raise ValueError('Untrusted controller directory')


def _load_helper(name):
    if name not in _HELPER_PINS: raise ValueError('Unreviewed preflight helper')
    path = Path(__file__).resolve(strict=True).parent / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or
                info.st_mode & 0o022 or info.st_size > 1024 * 1024):
            raise ValueError('Untrusted preflight helper')
        parts = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk: break
            parts.append(chunk); total += len(chunk)
            if total > 1024 * 1024: raise ValueError('Preflight helper too large')
        final = os.fstat(fd)
        named = path.lstat()
        if ((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) !=
                (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns) or
                (final.st_dev, final.st_ino) != (named.st_dev, named.st_ino)):
            raise ValueError('Preflight helper changed')
        raw = b''.join(parts).replace(b'\r\n', b'\n')
        if hashlib.sha256(raw).hexdigest() != _HELPER_PINS[name]:
            raise ValueError('Preflight helper digest differs')
    finally:
        os.close(fd)
    module = types.ModuleType('cf_catalog_' + name[:-3])
    module.__file__ = str(path)
    exec(compile(raw, str(path), 'exec'), module.__dict__)
    return module


def _production_preflight(lock_fd, expected_commit=None):
    if not isinstance(expected_commit, str) or not re.fullmatch(r'[0-9a-f]{40}', expected_commit):
        raise ValueError('Reviewed release commit required')
    source = _load_helper('controller_source_gate.py')
    release = _load_helper('release_gate.py')
    units = _load_helper('systemd_gate.py')
    directory = Path('/usr/local/libexec/wbozon-cd')
    _trusted_directory(directory)
    sources = source.read_sources(directory, source.PINS, owner=0)
    modules = source.load_verified(sources, ('github_artifact', 'native_release', 'finance_guard',
                                             'build_release', 'release_host', 'cd'), directory)
    cd = modules['cd']
    host = modules['release_host'].Host(cd.CONFIG)
    transaction = cd.Transaction(host)
    release.verify(host, transaction, cd.market_inventory, lock_fd=lock_fd,
                   expected_commit=expected_commit, expected_inventory=_REVIEWED_INVENTORY)
    units.absent(units.systemd_read, units.systemd_jobs)


def install_production(expected_commit=None):
    """Install inert artifacts only, with fixed destination paths and no args."""
    if PRODUCTION_GATES_IMPLEMENTED is not True:
        raise ValueError('Required production gates unavailable')
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('Requires Linux root')
    _trusted_source()
    templates = _templates()
    root = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _execute(root, templates, release_preflight=lambda lock: _production_preflight(lock, expected_commit))
    finally:
        os.close(root)


def main():
    if (len(sys.argv) != 3 or sys.argv[1] != '--install-inert' or
            not re.fullmatch(r'[0-9a-f]{40}', sys.argv[2])): return 2
    try:
        install_production(sys.argv[2])
        return 0
    except Exception:
        # No paths, tokens or exception bodies in journals/stdout/stderr.
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
