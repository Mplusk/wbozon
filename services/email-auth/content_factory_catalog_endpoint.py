"""Authentication boundary for the fixed local catalogue timer.

Only a digest is readable by the portal. The timer's independent random token
is supplied through a systemd credential; no provider keys appear in requests.
"""
import hashlib
import hmac
import os
import re
import stat

PATH = '/internal/content-factory/catalog/refresh'
_HASH_PATH = '/etc/3dprinta-model-catalog/token.sha256'
_PARENTS = ('/etc', '/etc/3dprinta-model-catalog')
_AUTH = re.compile(r'Bearer ([A-Za-z0-9_-]{43})\Z')
_HASH = re.compile(rb'[a-f0-9]{64}\Z')


def _read_digest():
    return read_service_digest(_HASH_PATH, _PARENTS)


def read_service_digest(filename, parents):
    """Read an independently provisioned digest from fixed root-owned paths."""
    for path in parents:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Invalid credential directory')
    fd = os.open(filename, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size != 64):
            raise ValueError('Invalid credential digest')
        value = os.read(fd, 65)
        if not _HASH.fullmatch(value):
            raise ValueError('Invalid credential digest')
        return value
    finally:
        os.close(fd)


def authenticate(environ, *, read_digest=_read_digest):
    """Reject unexpected requests and never return secrets or exception text."""
    try:
        if (environ.get('REQUEST_METHOD') != 'POST' or environ.get('PATH_INFO') != PATH
                or environ.get('QUERY_STRING', '') != '' or environ.get('CONTENT_LENGTH') != '0'
                or environ.get('HTTP_HOST') != '3dprinta.shop'):
            return False
        match = _AUTH.fullmatch(environ.get('HTTP_AUTHORIZATION', ''))
        if not match:
            return False
        actual = hashlib.sha256(match.group(1).encode('ascii')).hexdigest().encode('ascii')
        expected = read_digest()
        return isinstance(expected, bytes) and bool(_HASH.fullmatch(expected)) and hmac.compare_digest(actual, expected)
    except (OSError, ValueError, TypeError, UnicodeError):
        return False
