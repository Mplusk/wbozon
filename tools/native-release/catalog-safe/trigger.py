"""Fixed loopback trigger for the model-catalogue refresh endpoint.

This file is not an installer. The service-manager credential must be a random
token distinct from provider keys. No vault file is opened by this process.
"""
import http.client
import os
import re
import stat
import sys

_TOKEN = re.compile(rb'[A-Za-z0-9_-]{43}\Z')
_PATH = '/internal/content-factory/catalog/refresh'


def read_token(directory):
    if not isinstance(directory, str) or not os.path.isabs(directory):
        raise ValueError('Credential directory unavailable')
    path = os.path.join(directory, 'cf-catalog-token')
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 43:
            raise ValueError('Invalid credential')
        token = os.read(fd, 44)
        if not _TOKEN.fullmatch(token):
            raise ValueError('Invalid credential')
        return token.decode('ascii')
    finally:
        os.close(fd)


def trigger(token, *, connection_factory=http.client.HTTPConnection):
    if not isinstance(token, str) or not _TOKEN.fullmatch(token.encode('ascii')):
        raise ValueError('Invalid credential')
    connection = connection_factory('127.0.0.1', 18731, timeout=27)
    try:
        connection.request('POST', _PATH, body=b'', headers={
            'Host': '3dprinta.shop', 'Authorization': 'Bearer ' + token,
            'Content-Length': '0', 'Connection': 'close',
        })
        response = connection.getresponse()
        # Do not read or print response content; failures may be untrusted.
        return response.status == 204
    finally:
        connection.close()


def main():
    if len(sys.argv) != 1:
        return 2
    try:
        return 0 if trigger(read_token(os.environ.get('CREDENTIALS_DIRECTORY'))) else 1
    except Exception:
        # Do not print exception text, request headers, token, or response body.
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
