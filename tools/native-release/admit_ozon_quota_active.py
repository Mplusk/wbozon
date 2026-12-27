"""Admit only the reviewed Ozon quota activation on the verified production host."""
import hashlib
import os
import re
from pathlib import Path
import stat
import sys
import types

PREVIOUS = 'fee93a261cac9c6959d634a95530875cf4fce62a3a252a69f73ec48e09a21368'
APPROVED = 'fd7e9acca96ad8015bb7ff590e7f901b12886ccaed100aecc6bc66b9a2073928'
CONTROLLER_SHA = 'cc047569b3c7e754d0f754da647a38c44a369aa335fbe6468f5b476132b3b7b0'
ARTIFACT_SHA = '9ff5960bfb3ce387888a3887805117ebb850b4e48adb68d31f1408adad63ecfc'
BUNDLE = Path('/var/lib/3dprinta-catalog-upgrade-v1')
STAGE = Path('/var/lib/3dprinta-ozon-quota-active-v5')
GUARDS = {
    'controller_upgrade.py': '4489a89ee0eea062200dd0f78c108b82567c41b08df89127cecf8cc2d1da3ecc',
    'release_gate.py': '2e87e55f21cbd9c0562917727c40237f97e1a74379598a012368162d53832ee5',
    'controller_source_gate.py': '8f9b7917b7e266ba263d10db1b35ac9f3fa811592e90a1a1bc4f24ecf6c37d6b',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def candidate(current):
    previous = ("    '" + PREVIOUS + "',\n").encode('ascii')
    addition = ("    # Activate the sticky Ozon quota and durable acceptance queue.\n"
                "    '" + APPROVED + "',\n").encode('ascii')
    anchor, successor = previous + b')\n', previous + addition + b')\n'
    base = current.replace(successor, anchor, 1) if current.count(successor) == 1 else current
    if digest(base) != CONTROLLER_SHA or base.count(anchor) != 1:
        raise ValueError('Unknown installed controller')
    return base.replace(anchor, successor, 1)


def private_directory(path):
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Untrusted bundle path')
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Private bundle required')


def load_guard(name):
    path = BUNDLE / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size > 1024 * 1024):
            raise ValueError('Untrusted guard')
        raw = source.read(1024 * 1024 + 1)
    if digest(raw) != GUARDS[name]:
        raise ValueError('Unexpected guard version')
    module = types.ModuleType(name[:-3])
    module.__file__ = str(path)
    exec(compile(raw, str(path), 'exec'), module.__dict__)
    return module


def main():
    import fcntl
    if (sys.platform != 'linux' or os.geteuid() != 0 or not sys.flags.isolated or
            not sys.dont_write_bytecode or len(sys.argv) != 3 or sys.argv[1] not in ('check', 'apply') or
            re.fullmatch(r'[0-9a-f]{40}', sys.argv[2]) is None or
            Path(__file__) != STAGE / 'admit_ozon_quota_active.py'):
        raise ValueError('Run the verified staged helper with isolated system Python')
    private_directory(STAGE)
    private_directory(BUNDLE)
    guards = load_guard('controller_upgrade.py')
    source = load_guard('controller_source_gate.py')
    release = load_guard('release_gate.py')
    for path in (guards.INSTALLED, guards.STATE, guards.PORTAL):
        guards.directories(path, 0)
    fd = os.open(guards.STATE / 'deploy.lock', os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.check_lock(fd, guards.STATE / 'deploy.lock')
        controller = guards.INSTALLED / 'cd.py'
        current = guards.read(controller, 0, {0o644})
        new = candidate(current)
        guards.verify_cache(guards.INSTALLED, 'cd.py', 0)
        pins = {**source.PINS, 'github_artifact.py': ARTIFACT_SHA, 'cd.py': digest(current)}
        sources = source.read_sources(guards.INSTALLED, pins, owner=0)
        order = ('github_artifact', 'native_release', 'finance_guard', 'build_release', 'release_host', 'cd')
        modules = source.load_verified(sources, order, guards.INSTALLED)
        cd = modules['cd']
        host = modules['release_host'].Host(cd.CONFIG)
        txn = cd.Transaction(host)
        release.verify(host, txn, cd.market_inventory, lock_fd=fd,
                       expected_commit=sys.argv[2], expected_inventory=PREVIOUS)
        if sys.argv[1] == 'apply':
            if current != new:
                guards._replace(guards.INSTALLED, 'cd.py', CONTROLLER_SHA, new, 0)
            guards._sync(guards.INSTALLED)
            if guards.read(controller, 0, {0o644}) != new:
                raise ValueError('Controller readback differs')
        print('Verified Ozon quota activation controller', sys.argv[1], digest(new))
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()
