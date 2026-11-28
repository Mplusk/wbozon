"""Read-only release preflight; does not authorize or activate installation.

The caller must already hold the very same verified deploy.lock descriptor.
This is only one necessary gate, not a production installation entrypoint.
"""
import os
from pathlib import Path
import re
import stat


def check_lock(fd, path):
    if type(fd) is not int or fd < 0:
        raise ValueError('Deployment lock descriptor unavailable')
    descriptor = os.fstat(fd)
    target = os.stat(path, follow_symlinks=False)
    if (not stat.S_ISREG(descriptor.st_mode) or not stat.S_ISREG(target.st_mode)
            or descriptor.st_uid != os.geteuid() or target.st_uid != os.geteuid()
            or descriptor.st_nlink != 1 or target.st_nlink != 1
            or stat.S_IMODE(descriptor.st_mode) != 0o600 or stat.S_IMODE(target.st_mode) != 0o600
            or (descriptor.st_dev, descriptor.st_ino) != (target.st_dev, target.st_ino)):
        raise ValueError('Deployment lock identity differs')
    info = Path('/proc/self/fdinfo', str(fd)).read_text(encoding='ascii')
    pattern = r'^lock:\s+\d+: FLOCK\s+ADVISORY\s+WRITE\s+' + str(os.getpid()) + r'\s'
    if re.search(pattern, info, re.M) is None:
        raise ValueError('Deployment lock not held by this process')


def verify(host, transaction, inventory, *, lock_fd, expected_commit, expected_inventory):
    """Verify a stable already-deployed portal, with no credential access."""
    if (not callable(inventory) or not re.fullmatch(r'[0-9a-f]{40}', expected_commit) or
            not re.fullmatch(r'[0-9a-f]{64}', expected_inventory)):
        raise ValueError('Reviewed release pins required')
    lock = host.state / 'deploy.lock'
    check_lock(lock_fd, lock)
    if transaction.pending.exists() or transaction.pending.is_symlink():
        raise ValueError('A release or restore is pending')
    if transaction.market_hold.exists() or transaction.market_hold.is_symlink():
        raise ValueError('A marketplace hold is pending')
    name, sha = transaction.receipt()
    if (not re.fullmatch(re.escape(expected_commit) + r'-[1-9][0-9]{0,19}-[1-9][0-9]{0,4}', name)
            or not re.fullmatch(r'[0-9a-f]{64}', sha) or host.current() != name):
        raise ValueError('Unexpected active release')
    release = host.verify(name, sha)
    if inventory(release) != expected_inventory:
        raise ValueError('Unexpected service inventory')
    host.check_unit()
    host.settled()
    process = host.process(name)
    host.health()
    host.settled()
    if host.process(name) != process or host.current() != name or transaction.receipt() != (name, sha):
        raise ValueError('Portal changed during preflight')
    after_release = host.verify(name, sha)
    if after_release != release or inventory(after_release) != expected_inventory:
        raise ValueError('Release changed during preflight')
    host.check_unit()
    if transaction.pending.exists() or transaction.pending.is_symlink() or \
            transaction.market_hold.exists() or transaction.market_hold.is_symlink():
        raise ValueError('A pending operation appeared during preflight')
    check_lock(lock_fd, lock)
    return name
