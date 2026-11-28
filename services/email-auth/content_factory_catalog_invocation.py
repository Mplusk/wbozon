"""Fail-closed verification that this process belongs to the live portal unit.

The systemd invocation symlink is maintained under root-owned /run. A portal
restart gets a new invocation. Restore must separately stop every writer before
replacing the vault; this check is not a substitute for that barrier.
"""
import hmac
import os
import re
import stat

_UNIT = '3dprinta-portal.service'
_EPOCH = re.compile(r'[a-f0-9]{32}\Z')
_CGROUP = '0::/system.slice/' + _UNIT
_PARENTS = ('/run', '/run/systemd', '/run/systemd/units')
_LINK = '/run/systemd/units/invocation:' + _UNIT


def current():
    """Return the verified invocation or None, without logging environment."""
    try:
        epoch = os.environ.get('INVOCATION_ID')
        if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch):
            return None
        for path in _PARENTS:
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return None
        info = os.lstat(_LINK)
        if not stat.S_ISLNK(info.st_mode) or info.st_uid != 0:
            return None
        target = os.readlink(_LINK)
        if not _EPOCH.fullmatch(target) or not hmac.compare_digest(epoch, target):
            return None
        with open('/proc/self/cgroup', 'r', encoding='ascii') as stream:
            data = stream.read(4097)
        if len(data) > 4096 or data.strip() != _CGROUP:
            return None
        # Recheck after reading cgroup, to reject a concurrent service restart.
        if not hmac.compare_digest(os.readlink(_LINK), epoch):
            return None
        return epoch
    except (OSError, ValueError, UnicodeError):
        return None


def is_current(epoch):
    verified = current()
    return bool(isinstance(epoch, str) and verified and hmac.compare_digest(epoch, verified))
