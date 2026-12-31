"""Install the reviewed local Ozon queue timer on a verified release."""
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import types

STAGE = Path('/var/lib/3dprinta-ozon-acts-scheduler-v11')
BUNDLE = Path('/var/lib/3dprinta-catalog-upgrade-v1')
SYSTEM = Path('/etc/systemd/system')
ENVIRONMENT = Path('/etc/3dprinta-portal/acts-scheduler.env')
INVENTORY = 'fe476d2c25919b4f5550048e3866509045d9430ba93b779dc95ed8bda1f80f64'
CONTROLLER = 'a8a9a1a5c3636e68ae23fc0d7ad8c56d9094019f01d34ded59c98f5a5da06176'
ARTIFACT = '9ff5960bfb3ce387888a3887805117ebb850b4e48adb68d31f1408adad63ecfc'
UNITS = {
    'wbozon-ozon-acts.service': 'bec1573797ca3b4e7accc71ad514867e43fecf1fdee9a901d54cd313bee33b84',
    'wbozon-ozon-acts.timer': '4206d42d52d8c6083a213ea550be5290be30a6db60515116c1da122e8a24a10c',
}
GUARDS = {
    'controller_upgrade.py': '4489a89ee0eea062200dd0f78c108b82567c41b08df89127cecf8cc2d1da3ecc',
    'release_gate.py': '2e87e55f21cbd9c0562917727c40237f97e1a74379598a012368162d53832ee5',
    'controller_source_gate.py': '8f9b7917b7e266ba263d10db1b35ac9f3fa811592e90a1a1bc4f24ecf6c37d6b',
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def private_directory(path):
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Untrusted directory')
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Private stage required')


def read_root_file(path, *, max_size=1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or
                info.st_nlink != 1 or info.st_size > max_size):
            raise ValueError('Untrusted input file')
        return stream.read(max_size + 1)


def load_guard(name):
    path = BUNDLE / name
    raw = read_root_file(path)
    if digest(raw) != GUARDS[name]:
        raise ValueError('Unexpected guard version')
    module = types.ModuleType(name[:-3])
    module.__file__ = str(path)
    exec(compile(raw, str(path), 'exec'), module.__dict__)
    return module


def environment(config):
    host, port = config.get('host'), config.get('port')
    if (not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', host) or
            type(port) is not int or not 1 <= port <= 65535):
        raise ValueError('Invalid local portal configuration')
    return ('OZON_ACTS_PORTAL_HOST=' + host + '\nOZON_ACTS_PORTAL_PORT=' + str(port) + '\n').encode('ascii')


def verify_target(path, expected):
    if path.exists() or path.is_symlink():
        if read_root_file(path) != expected:
            raise ValueError('Refusing to replace existing configuration')


def install_once(path, data):
    verify_target(path, data)
    if path.exists():
        return
    fd, temporary = tempfile.mkstemp(prefix='.ozon-acts-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            os.fchmod(output.fileno(), 0o644)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, path, follow_symlinks=False)
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    finally:
        Path(temporary).unlink(missing_ok=True)
    if read_root_file(path) != data:
        raise ValueError('Installed configuration differs')


def command(args):
    subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE, timeout=45)


def main():
    import fcntl
    if (sys.platform != 'linux' or os.geteuid() != 0 or not sys.flags.isolated or
            not sys.dont_write_bytecode or len(sys.argv) != 3 or sys.argv[1] not in ('check', 'apply') or
            re.fullmatch(r'[0-9a-f]{40}', sys.argv[2]) is None or
            Path(__file__) != STAGE / 'install_ozon_acts_scheduler.py'):
        raise ValueError('Run the verified staged installer with the expected commit')
    private_directory(STAGE)
    private_directory(BUNDLE)
    guards = load_guard('controller_upgrade.py')
    source = load_guard('controller_source_gate.py')
    release = load_guard('release_gate.py')
    for path in (guards.INSTALLED, guards.STATE, guards.PORTAL, SYSTEM, ENVIRONMENT.parent):
        guards.directories(path, 0)
    fd = os.open(guards.STATE / 'deploy.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.check_lock(fd, guards.STATE / 'deploy.lock')
        pins = {**source.PINS, 'github_artifact.py': ARTIFACT, 'cd.py': CONTROLLER}
        sources = source.read_sources(guards.INSTALLED, pins, owner=0)
        modules = source.load_verified(sources,
            ('github_artifact', 'native_release', 'finance_guard', 'build_release', 'release_host', 'cd'), guards.INSTALLED)
        cd = modules['cd']
        host = modules['release_host'].Host(cd.CONFIG)
        release.verify(host, cd.Transaction(host), cd.market_inventory, lock_fd=fd,
                       expected_commit=sys.argv[2], expected_inventory=INVENTORY)
        files = {}
        for name, sha in UNITS.items():
            raw = read_root_file(STAGE / name)
            if digest(raw) != sha:
                raise ValueError('Unexpected scheduler unit')
            files[SYSTEM / name] = raw
        files[ENVIRONMENT] = environment(host.cfg)
        for path, data in files.items():
            verify_target(path, data)
        if sys.argv[1] == 'apply':
            for path, data in files.items():
                install_once(path, data)
            command(['/usr/bin/systemd-analyze', 'verify', str(SYSTEM / 'wbozon-ozon-acts.service'),
                     str(SYSTEM / 'wbozon-ozon-acts.timer')])
            command(['/usr/bin/systemctl', 'daemon-reload'])
            command(['/usr/bin/systemctl', 'enable', '--now', 'wbozon-ozon-acts.timer'])
            command(['/usr/bin/systemctl', 'is-active', '--quiet', 'wbozon-ozon-acts.timer'])
            host.health()
        print('Verified Ozon acceptance scheduler', sys.argv[1])
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()
