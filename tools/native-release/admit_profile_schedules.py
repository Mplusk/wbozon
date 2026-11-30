"""Admit one reviewed portal inventory, using the installed catalog transaction guards."""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import types

BASE = '3a22320172841996842ff0877e0dadc5bc3b9dc8'
PREVIOUS = '3f956e0e1d67f3db3c2464d353e892b6b6dea6b4840434d26878fe4807a1b999'
APPROVED = 'b337a36aa093f59832564bb33244dbf935b2a10c371594dcde464409fdebeb49'
CONTROLLER_SHA = '5d245ddd89d0550bd890b8cc5864bcb1ad681ca4e79372fdb6fb290bbad16b49'
BUNDLE = Path('/var/lib/3dprinta-catalog-upgrade-v1')
STAGE = Path('/var/lib/3dprinta-profile-schedules-v1')
PRODUCT_STAGE = Path('/var/lib/3dprinta-product-weekdays-v1')
ANALYTICS_STAGE = Path('/var/lib/3dprinta-instagram-analytics-v1')
PROFILES = (BASE, PREVIOUS, APPROVED, CONTROLLER_SHA)
PRODUCTS = ('3298500aafaf2e2e45ac999bebc3bda9fa8b8765', APPROVED,
            '8e6df7e5a33264c717cb272f0fed5150c3aa9c4d3e9bb74ba2e00e7db659d935',
            'c16a3bf07f3511cbc4ac09bf2dbcbfc6720afc85a7c3486bd71265fe16483bf0')
ANALYTICS = ('f32bff13a1ab06e8e153b2034f5e587ae7f9ca0e', PRODUCTS[2],
             'c025c868f6d068f39f324f0ad688ef7e6ccaa1303ce0b7ad9e5272ef23321a1e',
             '4d1941e1ab4ce7b8ef83f682d048dd2b154c31971ef003ea5dec4290271f3a07')
GUARDS = {
    'controller_upgrade.py': '4489a89ee0eea062200dd0f78c108b82567c41b08df89127cecf8cc2d1da3ecc',
    'release_gate.py': '2e87e55f21cbd9c0562917727c40237f97e1a74379598a012368162d53832ee5',
    'controller_source_gate.py': '8f9b7917b7e266ba263d10db1b35ac9f3fa811592e90a1a1bc4f24ecf6c37d6b',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def private_directory(folder):
    for parent in (*reversed(folder.parents), folder):
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError('Untrusted bundle path')
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise ValueError('Private bundle required')


def load_guard(name):
    path = BUNDLE / name
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o022
                or st.st_nlink != 1 or st.st_size > 1024 * 1024):
            raise ValueError('Untrusted guard')
        data = f.read(1024 * 1024 + 1)
        if digest(data) != GUARDS[name]:
            raise ValueError('Unexpected guard version')
    module = types.ModuleType(name[:-3])
    module.__file__ = str(path)
    exec(compile(data, str(path), 'exec'), module.__dict__)
    return module


def candidate(current, policy=PROFILES):
    """The only allowed difference is adding a single literal to the end of the tuple."""
    _, previous, approved, controller_sha = policy
    if policy not in (PROFILES, PRODUCTS, ANALYTICS) or not re.fullmatch(r'[0-9a-f]{64}', approved) or approved == previous:
        raise ValueError('Reviewed inventory required')
    previous_line = ("    '" + previous + "',\n").encode('ascii')
    addition = ("    '" + approved + "',\n").encode('ascii')
    anchor = previous_line + b')\n'
    successor = previous_line + addition + b')\n'
    if current.count(successor) == 1:
        base = current.replace(successor, anchor, 1)
    else:
        base = current
    if digest(base) != controller_sha or base.count(anchor) != 1:
        raise ValueError('Unknown installed controller')
    return base.replace(anchor, successor, 1)


def main():
    import fcntl
    stage = Path(__file__).parent
    if (sys.platform != 'linux' or os.geteuid() != 0 or not sys.flags.isolated or
            not sys.dont_write_bytecode or sys.argv[1:] not in (['check'], ['apply']) or
            stage not in (STAGE, PRODUCT_STAGE, ANALYTICS_STAGE) or Path(__file__).name != 'admit_profile_schedules.py'):
        raise ValueError('Run the verified staged helper with isolated system Python')
    policy = ANALYTICS if stage == ANALYTICS_STAGE else PRODUCTS if stage == PRODUCT_STAGE else PROFILES
    base, previous, _, controller_sha = policy
    private_directory(stage)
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
        new = candidate(current, policy)
        guards.verify_cache(guards.INSTALLED, 'cd.py', 0)
        pins = {**source.PINS, 'cd.py': digest(current)}
        sources = source.read_sources(guards.INSTALLED, pins, owner=0)
        order = ('github_artifact', 'native_release', 'finance_guard', 'build_release', 'release_host', 'cd')
        modules = source.load_verified(sources, order, guards.INSTALLED)
        cd = modules['cd']
        host = modules['release_host'].Host(cd.CONFIG)
        txn = cd.Transaction(host)
        release.verify(host, txn, cd.market_inventory, lock_fd=fd, expected_commit=base, expected_inventory=previous)
        if sys.argv[1] == 'apply':
            if current != new:
                guards._replace(guards.INSTALLED, 'cd.py', controller_sha, new, 0)
            # On retry this also completes a directory fsync interrupted after rename.
            guards._sync(guards.INSTALLED)
            if guards.read(controller, 0, {0o644}) != new:
                raise ValueError('Controller readback differs')
        print('Verified profile schedules controller', sys.argv[1], digest(new))
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()
