"""Install and activate the catalog timer for a verified portal release."""
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
import types
from contextlib import ExitStack
from pathlib import Path

_JOURNAL = 'catalog-installer.journal'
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
    'systemd_gate.py': '21103e299514a896b60450225f839b07ff3441d3396ce7ecf4b0234c499a06c1',
    'activation_file_gate.py': 'bd7aa93fedbd33f05b897f148e7430a6216613783225fbf41ef0ec7d246f2b03',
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


def _systemd_preflight(root, etc_systemd, stack, *, resume=False):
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
            if resume and directory == etc_systemd and name in _UNIT_NAMES[:2]:
                continue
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


def _new_file(directory, name, mode, data):
    # O_TMPFILE has no pathname until all data and metadata are durable. A
    # killed installer cannot leave a partial token or multiply-linked output.
    import ctypes
    fd = os.open('.', os.O_WRONLY | os.O_TMPFILE | os.O_CLOEXEC, mode, dir_fd=directory)
    try:
        os.fchmod(fd, mode)
        _write(fd, data)
        linkat = ctypes.CDLL(None, use_errno=True).linkat
        if linkat(fd, b'', directory, os.fsencode(name), 0x1000) != 0:  # AT_EMPTY_PATH
            raise OSError(ctypes.get_errno(), 'Cannot publish catalog file')
        os.fsync(directory)
    finally:
        os.close(fd)


def _publish(directory, name, mode, data):
    _new_file(directory, name, mode, data)


def _deploy_lock(state, stack):
    import fcntl
    lock = os.open('deploy.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=state)
    stack.callback(os.close, lock)
    info = os.fstat(lock)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or
            stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('Untrusted deployment lock')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    current = os.stat('deploy.lock', dir_fd=state, follow_symlinks=False)
    if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino) or current.st_nlink != 1 or
            current.st_mode != info.st_mode or current.st_uid != info.st_uid):
        raise ValueError('Deployment lock changed after acquisition')
    return lock


def _execute(root_fd, templates, *, release_preflight=None, resume=False):
    root_info = os.fstat(root_fd)
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 0 or root_info.st_mode & 0o022:
        raise ValueError('Untrusted root')
    with ExitStack() as stack:
        state = _walk(root_fd, 'var/lib/3dprinta-native-deployer', stack, private=True)
        lock = _deploy_lock(state, stack)
        for name in ('pending.json', 'catalog-activation.intent', 'catalog-activation.complete'):
            _absent(state, name)
        if not resume:
            _absent(state, _JOURNAL)
            _absent(state, 'catalog-installer.ready')
        app_root = _walk(root_fd, 'opt/3dprinta-portal', stack)
        _absent(app_root, '.market-cutover-pending')
        etc = _walk(root_fd, 'etc', stack)
        libexec = _walk(root_fd, 'usr/local/libexec', stack)
        systemd = _walk(root_fd, 'etc/systemd/system', stack)
        _systemd_preflight(root_fd, systemd, stack, resume=resume)
        if not resume:
            _absent(etc, '3dprinta-model-catalog')
            for directory, name in ((libexec, _OUTPUTS[2][1]), (systemd, _OUTPUTS[3][1]), (systemd, _OUTPUTS[4][1])):
                _absent(directory, name)
        for directory in (libexec, systemd, state):
            if any(item.startswith(_STAGE) for item in os.listdir(directory)):
                raise ValueError('Unreconciled staged file')
        # The release and systemd checks must run under this lock before writes.
        if release_preflight is not None:
            if not callable(release_preflight): raise ValueError('Invalid release preflight')
            release_preflight(lock)
        file_gate = _load_helper('activation_file_gate.py')
        metadata = {'version': 1, 'event': 'started',
                    'files': [p + '/' + n for p, n, _, _ in _OUTPUTS], 'templates': _TEMPLATES,
                    'installer_sha256': hashlib.sha256(Path(__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest()}
        if resume:
            records = file_gate._read(state, _JOURNAL, 0o600, 0).splitlines(keepends=True)
            if len(records) == 2:
                file_gate.verify(root_fd, owner=0, installer_sha256=metadata['installer_sha256'])
                return
            if len(records) != 1:
                raise ValueError('Incomplete installation journal')
            header = records[0]
            parsed = json.loads(header, object_pairs_hook=file_gate._unique)
            stamp = parsed.pop('timestamp')
            if type(stamp) is not int or stamp < 0 or parsed != metadata:
                raise ValueError('Installation journal differs')
        else:
            header = (json.dumps(dict(metadata, timestamp=int(time.time())), sort_keys=True,
                                 separators=(',', ':')) + '\n').encode()
            _new_file(state, _JOURNAL, 0o600, header)
        try:
            os.mkdir('3dprinta-model-catalog', mode=0o755, dir_fd=etc)
        except FileExistsError:
            if not resume: raise
        cred = _dir(etc, '3dprinta-model-catalog')
        stack.callback(os.close, cred)
        if set(os.listdir(cred)) - {'token', 'token.sha256'}:
            raise ValueError('Unexpected catalog credential files')
        os.fchmod(cred, 0o755)
        os.fsync(etc)
        try:
            token = file_gate._read(cred, 'token', 0o600, 0)
        except FileNotFoundError:
            token = secrets.token_urlsafe(32).encode('ascii')
        if not re.fullmatch(rb'[A-Za-z0-9_-]{43}', token): raise ValueError('Invalid token')
        data = {**templates, 'token': token, 'digest': hashlib.sha256(token).hexdigest().encode('ascii')}
        targets = (cred, cred, libexec, systemd, systemd)
        missing = []
        for directory, (_, name, mode, source) in zip(targets, _OUTPUTS):
            try:
                current = file_gate._read(directory, name, mode, 0)
            except FileNotFoundError:
                missing.append((directory, name, mode, source))
                continue
            if not resume or missing or current != data[source]:
                raise ValueError('Previous installation differs')
        for directory, name, mode, source in missing:
            _publish(directory, name, mode, data[source])
        ready = header + b'{"event":"complete","version":1}\n'
        try:
            previous = file_gate._read(state, 'catalog-installer.ready', 0o600, 0)
        except FileNotFoundError:
            _new_file(state, 'catalog-installer.ready', 0o600, ready)
        else:
            if previous != ready: raise ValueError('Unexpected staged journal')
        os.replace('catalog-installer.ready', _JOURNAL, src_dir_fd=state, dst_dir_fd=state)
        os.fsync(state)


def install_fixture(root, *, release_preflight=None, resume=False):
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
        _execute(fd, _templates(), release_preflight=release_preflight, resume=resume)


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


def _release_check(lock_fd, expected_commit=None):
    if not isinstance(expected_commit, str) or not re.fullmatch(r'[0-9a-f]{40}', expected_commit):
        raise ValueError('Reviewed release commit required')
    source = _load_helper('controller_source_gate.py')
    release = _load_helper('release_gate.py')
    directory = Path('/usr/local/libexec/wbozon-cd')
    _trusted_directory(directory)
    sources = source.read_sources(directory, source.PINS, owner=0)
    modules = source.load_verified(sources, ('github_artifact', 'native_release', 'finance_guard',
                                             'build_release', 'release_host', 'cd'), directory)
    cd = modules['cd']
    host = modules['release_host'].Host(cd.CONFIG)
    transaction = cd.Transaction(host)
    def verify():
        return release.verify(host, transaction, cd.market_inventory, lock_fd=lock_fd,
                              expected_commit=expected_commit, expected_inventory=_REVIEWED_INVENTORY)
    return verify


def _production_preflight(lock_fd, expected_commit=None, *, resume=False):
    _release_check(lock_fd, expected_commit)()
    units = _load_helper('systemd_gate.py')
    if not resume:
        units.absent(units.systemd_read, units.systemd_jobs)
        return
    for unit in (units.TIMER, units.SERVICE, *units.LEGACY):
        if units.systemd_jobs(unit):
            raise ValueError('Outstanding catalog systemd job')
        state = units.systemd_read(unit, units.UNLOADED_FIELDS)
        if state == {'LoadState': 'not-found', 'ActiveState': 'inactive', 'FragmentPath': ''}:
            continue
        if unit in units.LEGACY or state != {'LoadState': 'loaded', 'ActiveState': 'inactive',
                                             'FragmentPath': units.ROOT + unit}:
            raise ValueError('Unexpected unit during catalog installation')


def install_production(expected_commit=None, *, resume=False):
    """Install inert artifacts for the selected, already active candidate."""
    if not isinstance(expected_commit, str) or not re.fullmatch(r'[0-9a-f]{40}', expected_commit):
        raise ValueError('Reviewed release commit required')
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('Requires Linux root')
    _trusted_source()
    templates = _templates()
    root = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _execute(root, templates, resume=resume,
                 release_preflight=lambda lock: _production_preflight(lock, expected_commit, resume=resume))
    finally:
        os.close(root)


def _activation_marker(state, name, record):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=state)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or
                stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != len(record) or
                os.read(fd, len(record) + 1) != record):
            raise ValueError('Conflicting catalog activation record')
    finally:
        os.close(fd)
    return True


def _record_activation(state, name, record):
    # Atomic rename under the deployment lock. A failed write leaves an inert
    # temporary file containing only the release identity.
    tmp = '.catalog-activation-' + secrets.token_hex(16)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=state)
    try:
        os.fchmod(fd, 0o600)
        _write(fd, record)
    finally:
        os.close(fd)
    _absent(state, name)
    os.rename(tmp, name, src_dir_fd=state, dst_dir_fd=state)
    os.fsync(state)


def _timer_command(action):
    timer = _OUTPUTS[4][1]
    if action == 'enable':
        # Install this timer's single WantedBy link directly. Enabling through
        # the manager dirties its unit cache, including unrelated loaded units.
        parent = Path('/etc/systemd/system/timers.target.wants')
        _trusted_directory(parent)
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.symlink('../' + timer, timer, dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)
        return
    if action != 'start':
        raise ValueError('Invalid timer transition')
    subprocess.run(['/usr/bin/systemctl', '--job-mode=fail', 'start', timer], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True,
                   env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'})


def _activate(state, release_name, check_files, check_units, command):
    record = (release_name + '\n').encode('ascii')
    intent = 'catalog-activation.intent'
    complete = 'catalog-activation.complete'
    started = _activation_marker(state, intent, record)
    finished = _activation_marker(state, complete, record)
    if finished and not started:
        raise ValueError('Invalid catalog activation journal')
    check_files()
    observed = check_units(reconcile=started)
    waiting = ('enabled', 'active', 'waiting')
    if finished:
        if observed != waiting:
            raise ValueError('Previously activated timer changed')
        return
    if not started:
        if observed != ('disabled', 'inactive', 'dead'):
            raise ValueError('Unexpected prior timer state')
        _record_activation(state, intent, record)
    if observed == ('disabled', 'inactive', 'dead'):
        command('enable')
        observed = check_units(reconcile=True)
    if observed == ('enabled', 'inactive', 'dead'):
        check_files()
        command('start')
        observed = check_units(reconcile=True)
    if observed != waiting:
        raise ValueError('Catalog timer did not reach waiting state')
    check_files()
    _record_activation(state, complete, record)


def activate_production(expected_commit):
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise ValueError('Requires Linux root')
    _trusted_source()
    files = _load_helper('activation_file_gate.py')
    units = _load_helper('systemd_gate.py')
    installer_digest = hashlib.sha256(Path(__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest()
    with ExitStack() as stack:
        root = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        stack.callback(os.close, root)
        state = _walk(root, 'var/lib/3dprinta-native-deployer', stack, private=True)
        lock = _deploy_lock(state, stack)
        verify = _release_check(lock, expected_commit)
        name = verify()
        _activate(state, name, lambda: files.verify(root, owner=0, installer_sha256=installer_digest),
                  lambda **kw: units.preactivation(units.systemd_read, units.systemd_jobs, **kw),
                  _timer_command)
        if verify() != name:
            raise ValueError('Active release changed during activation')


def main():
    if (len(sys.argv) != 3 or sys.argv[1] not in ('--install-inert', '--resume-inert', '--activate') or
            not re.fullmatch(r'[0-9a-f]{40}', sys.argv[2])): return 2
    try:
        if sys.argv[1] in ('--install-inert', '--resume-inert'):
            install_production(sys.argv[2], resume=sys.argv[1] == '--resume-inert')
        else:
            activate_production(sys.argv[2])
        return 0
    except Exception:
        # No paths, tokens or exception bodies in journals/stdout/stderr.
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
