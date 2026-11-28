"""UNREVIEWED fixture wrapper around the real portal app, never production."""
import os
import hmac
import json
import re
import stat
import sys
from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from synthetic_portal_seed import seed_session, verify_existing

# Check the marker before create_portal() can initialize any SQLite schema.
verify_existing()
# Exercise a due run at any CI start time. Only the eligibility clock in
# this disposable worker changes. Lease duration and provider timeouts use real time.
import content_factory_catalog_run
def _due_time():
    return datetime.now(ZoneInfo('Europe/Moscow')).replace(hour=12).timestamp()
content_factory_catalog_run.run = partial(content_factory_catalog_run.run, clock=_due_time)
from portal import create_portal
application = create_portal()
if application.catalog_atomic is None or application.model_catalog is None:
    raise RuntimeError('Synthetic catalogue composition unavailable')
seed_session(application.login)

_REAL_APPLICATION = application
_PATH = '/__fixture__/catalog'
_ALLOWED = {'gpt-demo-alpha', 'models/gemini-demo-image', 'models/veo-demo-video'}


def _token():
    directory = os.environ.get('CREDENTIALS_DIRECTORY', '')
    if not os.path.isabs(directory): raise ValueError('Synthetic inspection credential unavailable')
    fd = os.open(os.path.join(directory, 'fixture-inspect-token'),
                 os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        value = os.read(fd, 44)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid())
                or not re.fullmatch(rb'[A-Za-z0-9_-]{43}', value)):
            raise ValueError('Invalid synthetic inspection credential')
        return value
    finally:
        os.close(fd)


def _reply(start, status, payload):
    data = json.dumps(payload, separators=(',', ':')).encode('ascii')
    start(status, [('Content-Type', 'application/json'), ('Cache-Control', 'no-store'),
                   ('Content-Length', str(len(data)))])
    return [data]


def application(environ, start):
    if environ.get('PATH_INFO') != _PATH:
        return _REAL_APPLICATION(environ, start)
    try:
        # Revalidate the fixture marker and current systemd invocation for every
        # test request; no fixture write operation is exposed by this wrapper.
        verify_existing()
        auth = environ.get('HTTP_AUTHORIZATION', '')
        supplied = auth[7:].encode('ascii') if auth.startswith('Bearer ') else b''
        if (environ.get('REQUEST_METHOD') != 'GET' or environ.get('QUERY_STRING', '')
                or environ.get('REMOTE_ADDR') != '127.0.0.1'
                or environ.get('HTTP_HOST') != '3dprinta.shop'
                or not hmac.compare_digest(supplied, _token())):
            return _reply(start, '404 Not Found', {})
        result = {}
        for provider in ('openai', 'gemini'):
            cached = _REAL_APPLICATION.catalog_atomic.read(provider)
            attempt = _REAL_APPLICATION.catalog_atomic.attempt(provider)
            if cached is not None and (not isinstance(cached, dict)
                    or any(value not in _ALLOWED for value in cached.get('ids', []))):
                raise ValueError('Unexpected synthetic catalogue')
            result[provider] = {'cache': cached, 'attempt': attempt}
        return _reply(start, '200 OK', result)
    except Exception:
        # Never include values, provider responses, or exception bodies.
        return _reply(start, '503 Service Unavailable', {})
