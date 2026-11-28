"""Install the restore fix before authorizing the catalog portal release.

Both intermediate generations run the predecessor portal. A running broker
may have imported the original restore module. Wait for that cohort before
publishing cd.py, which is the first operation permitting the new portal.
The installed pair is the durable state. Recovery validates it and converges
forward. No service is stopped or restarted by this procedure.
"""
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

STAGE = Path('/var/lib/3dprinta-catalog-upgrade-v1')
INSTALLED = Path('/usr/local/libexec/wbozon-cd')
STATE = Path('/var/lib/3dprinta-native-deployer')
PORTAL = Path('/opt/3dprinta-portal')
BASELINE = '24b35fb10ced2b9b9d68462894dccd662628c749-46083089338-2'
NAMES = ('restore_controller.py', 'cd.py')
OLD = ('47540d6493787c1f30c15fab0011e126bd4ef9ea1de5c77e668cdda3286f7f03',
       'a3c9c87463bbe8e09263832713bc1ff9e8029221faa7737cd470232d63190cd8')
NEW = ('2e09457de753d740eef2ae1fa74c6e6e3b2123cbfc63333121b00e93a07e648c',
       'eb64ea300f030dad4f1daefb4fe88c4ef51bb14eef19914926ee2153d728c18b')
UNITS = {
    'wbozon-restore.socket': '9b440a9abe826101ffb15feca112aa0dfd2460b9b938af7906b45e0646ee2901',
    'wbozon-restore@.service': 'c8a6d898a7896acc95f5bdee93ba5daccb6e028712872066781d808f96e49292',
}
IMPORT_PINS = {
    'restore_broker.py': '471bb4338a1ab1c931175d6806d46d49f447888785b44dba31282d9e770808ff',
    'release_host.py': '7c4efc42183376c3b4a8ef908a2cfe52a9ef1d7833fb44b6489d9a2c7db1954a',
    'dispatch.py': '47a81e433124ebddcff6578226c6100577d239ea4c24ce2eb502aca0af86d173',
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def directories(path, owner):
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise ValueError('Untrusted directory in controller path')


def read(path, owner, modes=None, max_size=1024*1024):
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != owner or before.st_nlink != 1
                or before.st_size > max_size or before.st_mode & 0o022
                or modes and stat.S_IMODE(before.st_mode) not in modes):
            raise ValueError('Untrusted controller input')
        raw = source.read(max_size + 1)
        after = os.fstat(fd)
        if (len(raw) != before.st_size or before.st_ctime_ns != after.st_ctime_ns
                or not os.path.samestat(after, path.lstat())):
            raise ValueError('Controller input changed during inspection')
        return raw


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_cache(directory, name, owner):
    # The installed broker uses Python -I, which may still read pyc files.
    # Ordinary timestamp caches record source length (the two pins have
    # different lengths). Checked-hash caches verify source contents.
    cache = Path(importlib.util.cache_from_source(str(directory / name)))
    if os.path.lexists(cache.parent):
        info = cache.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise ValueError('Untrusted bytecode directory')
    if os.path.lexists(cache):
        raw = read(cache, owner)
        if (len(raw) < 16 or raw[:4] != importlib.util.MAGIC_NUMBER or
                int.from_bytes(raw[4:8], 'little') not in (0, 3)):
            raise ValueError('Unsupported controller bytecode invalidation')


def _replace(directory, name, before, after, owner):
    destination = directory / name
    old = read(destination, owner, {0o644})
    if digest(old) != before or len(old) == len(after):
        raise ValueError('Installed controller differs from expected predecessor')
    # Random names are outside the Python import namespace. A killed writer
    # can leave an inert scratch file. The next run needs no unverified file.
    with tempfile.NamedTemporaryFile(prefix='.catalog-stage-', dir=directory, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(after)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            if read(tmp, owner, {0o644}) != after:
                raise ValueError('Staged controller readback differs')
            verify_cache(directory, name, owner)
            if digest(read(destination, owner, {0o644})) != before:
                raise ValueError('Controller changed during staging')
            os.replace(tmp, destination)
            _sync(directory)
            if read(destination, owner, {0o644}) != after:
                raise ValueError('Installed controller failed readback')
        finally:
            tmp.unlink(missing_ok=True)


def inspect(installed, stage):
    owner = os.geteuid()
    proposed = [read(stage / name, owner, {0o600, 0o644}) for name in NAMES]
    if tuple(map(digest, proposed)) != NEW:
        raise ValueError('Candidate source does not match verified version')
    for name, source in zip(NAMES, proposed):
        compile(source, name, 'exec')
        verify_cache(installed, name, owner)
    pair = tuple(digest(read(installed / name, owner, {0o644})) for name in NAMES)
    if pair not in (OLD, (NEW[0], OLD[1]), NEW):
        raise ValueError('Unknown installed controller pair')
    return pair, proposed


def transition(installed, stage, *, validate, drain):
    owner = os.geteuid()
    pair, proposed = inspect(installed, stage)
    validate()
    if pair == NEW:
        _sync(installed)
        return
    if pair[0] == OLD[0]:
        _replace(installed, NAMES[0], OLD[0], proposed[0], owner)
    # Also fsync on resume if a previous process died between rename and fsync.
    _sync(installed)
    drain()
    validate()
    pair, proposed = inspect(installed, stage)
    if pair != (NEW[0], OLD[1]):
        raise ValueError('Controller changed while brokers drained')
    _replace(installed, NAMES[1], OLD[1], proposed[1], owner)
    if inspect(installed, stage)[0] != NEW:
        raise ValueError('Controller transition incomplete')


def broker_processes(proc):
    result = set()
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            groups = (process / 'cgroup').read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if re.search(rb'/wbozon-restore@[^/\n]+\.service(?:/|\n|$)', groups):
            result.add(process.name)
    return result


def drain_brokers(proc=Path('/proc'), timeout=45):
    # A broker that could have imported old source existed in its service
    # cgroup before the restore rename. New connections remain available.
    end = time.monotonic() + timeout
    while broker_processes(proc):
        if time.monotonic() >= end:
            raise ValueError('Restore requests still in flight. Retry recovery when idle.')
        time.sleep(.2)


@contextlib.contextmanager
def held_deployment_lock():
    path = STATE / 'deploy.lock'
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid or meta.st_nlink != 1
                or stat.S_IMODE(meta.st_mode) != 0o600):
            raise ValueError('Unexpected deployment lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def check():
            current = path.lstat()
            if not os.path.samestat(meta, current) or current.st_nlink != 1:
                raise ValueError('Deployment lock changed')
        check()
        yield check
    finally:
        os.close(fd)


def validate_host():
    if (os.path.lexists(STATE / 'pending.json') or
            os.path.lexists(PORTAL / '.market-cutover-pending')):
        raise ValueError('A deployment, restore or marketplace cutover is pending')
    link = PORTAL / 'current'
    if (not stat.S_ISLNK(link.lstat().st_mode) or link.lstat().st_uid != 0 or
            link.resolve(strict=True) != PORTAL / 'releases' / BASELINE):
        raise ValueError('Expected predecessor portal release')
    receipt = json.loads(read(STATE / 'active.json', 0))
    if receipt.get('release') != BASELINE:
        raise ValueError('Expected predecessor deployment receipt')
    manifest = link.resolve() / 'MANIFEST.json'
    if (receipt.get('manifest') != '4f7ebb280cd5b9b164803cf9201b4eb6af0667eebbad2e852dc86220c10a1a57'
            or digest(read(manifest, 0, max_size=32*1024*1024)) != receipt['manifest']):
        raise ValueError('Portal receipt and manifest differ')
    for name, expected in IMPORT_PINS.items():
        if digest(read(INSTALLED / name, 0).replace(b'\r\n', b'\n')) != expected:
            raise ValueError('Controller dependency differs from predecessor')
    for name, expected in UNITS.items():
        if digest(read(Path('/etc/systemd/system') / name, 0, {0o644})) != expected:
            raise ValueError('Restore unit differs from predecessor')
    if '0::' not in Path('/proc/self/cgroup').read_text():
        raise ValueError('Unified cgroup hierarchy required')
    # An instantiated service is queried so systemd resolves template drop-ins.
    for unit in ('wbozon-restore.socket', 'wbozon-restore@catalogprobe.service'):
        raw = subprocess.check_output(['/usr/bin/systemctl', 'show', '--all', unit,
            '-p', 'NeedDaemonReload', '-p', 'LoadState', '-p', 'DropInPaths', '-p', 'FragmentPath'],
            timeout=10, text=True, env={'PATH': '/usr/bin:/bin', 'LANG': 'C'})
        expected_path = '/etc/systemd/system/' + unit.replace('@catalogprobe.', '@.')
        if dict(line.split('=', 1) for line in raw.splitlines() if '=' in line) != {
                'LoadState': 'loaded', 'NeedDaemonReload': 'no', 'DropInPaths': '',
                'FragmentPath': expected_path}:
            raise ValueError('Unexpected effective restore unit')


def main():
    if (sys.argv[1:] not in (['apply'], ['recover'], ['check']) or sys.platform != 'linux'
            or os.geteuid() != 0 or not sys.flags.isolated or not sys.dont_write_bytecode
            or Path(__file__).absolute() != STAGE / 'controller_upgrade.py'):
        raise ValueError('Use the verified private installation with isolated system Python')
    for path in (INSTALLED, STATE, PORTAL, STAGE, Path('/etc/systemd/system')):
        directories(path, 0)
    if stat.S_IMODE(STAGE.stat().st_mode) != 0o700:
        raise ValueError('Private controller staging directory required')
    read(STAGE / 'controller_upgrade.py', 0, {0o600, 0o644})
    with held_deployment_lock() as check_lock:
        def validate():
            check_lock()
            validate_host()
        if sys.argv[1] == 'check':
            validate()
            inspect(INSTALLED, STAGE)
            print('Controller inputs verified')
            return
        transition(INSTALLED, STAGE, validate=validate, drain=drain_brokers)
        print('Controller transition verified')


if __name__ == '__main__':
    main()
