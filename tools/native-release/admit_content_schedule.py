"""Admit one reviewed portal inventory, using the installed catalog transaction guards."""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import types

BASE = 'd88ce21e7c0715f007efaecad18444983eea389a'
PREVIOUS = '0d1ba6a8e1ccb8f3e454b05a633d1205a5527db56b068d7c30acb089eb75873a'
REPLACED = '58c8006ba0fb3758c8e42a0f5ec5a8cab470a68d03c85251e9b68a3f01cb772d'
APPROVED = 'a91dd64059240bef401aacf743404eb98089525406705ec692feb1b167d7a2b9'
CONTROLLER_SHA = '62068d568030031c27523a9ad0a7eb9ede73fe34fa2ef342d7a1a39c32a24e66'
BUNDLE = Path('/var/lib/3dprinta-catalog-upgrade-v1')
STAGE = Path('/var/lib/3dprinta-content-schedule-v1')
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


def candidate(current):
    """Replace only the uninstalled successor with the reviewed successor."""
    if not re.fullmatch(r'[0-9a-f]{64}', APPROVED) or APPROVED in (PREVIOUS, REPLACED):
        raise ValueError('Reviewed inventory required')
    previous_line = ("    '" + PREVIOUS + "',\n").encode('ascii')
    old_line = ("    '" + REPLACED + "',\n").encode('ascii')
    new_line = ("    '" + APPROVED + "',\n").encode('ascii')
    anchor = previous_line + old_line + b')\n'
    comment = b'    # Distinct source length invalidates timestamp bytecode caches.\n'
    successor = previous_line + comment + new_line + b')\n'
    if current.count(successor) == 1:
        base = current.replace(successor, anchor, 1)
    else:
        base = current
    if digest(base) != CONTROLLER_SHA or base.count(anchor) != 1:
        raise ValueError('Unknown installed controller')
    return base.replace(anchor, successor, 1)


def main():
    import fcntl
    if (sys.platform != 'linux' or os.geteuid() != 0 or not sys.flags.isolated or
            not sys.dont_write_bytecode or sys.argv[1:] not in (['check'], ['apply']) or
            Path(__file__) != STAGE / 'admit_content_schedule.py'):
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
        pins = {**source.PINS, 'cd.py': digest(current)}
        sources = source.read_sources(guards.INSTALLED, pins, owner=0)
        order = ('github_artifact', 'native_release', 'finance_guard', 'build_release', 'release_host', 'cd')
        modules = source.load_verified(sources, order, guards.INSTALLED)
        cd = modules['cd']
        host = modules['release_host'].Host(cd.CONFIG)
        txn = cd.Transaction(host)
        release.verify(host, txn, cd.market_inventory, lock_fd=fd, expected_commit=BASE, expected_inventory=PREVIOUS)
        if sys.argv[1] == 'apply':
            if current != new:
                guards._replace(guards.INSTALLED, 'cd.py', CONTROLLER_SHA, new, 0)
            # On retry this also completes a directory fsync interrupted after rename.
            guards._sync(guards.INSTALLED)
            if guards.read(controller, 0, {0o644}) != new:
                raise ValueError('Controller readback differs')
        print('Verified content schedule controller', sys.argv[1], digest(new))
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()

