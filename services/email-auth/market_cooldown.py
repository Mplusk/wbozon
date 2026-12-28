"""Apply the same durable provider deadline to reports and legacy HTTP requests."""
import contextlib
import contextvars
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import urllib.error
from urllib.parse import urlsplit

import finance_gate
import retry_policy
import time


_service = Path(__file__).resolve().parent
# Only native, immutable deployments have a controller-owned bootstrap fence.
BOOTSTRAP_HOLD = (
    _service.parents[2] / '.market-cutover-pending'
    if _service.name == 'service' and _service.parent.parent.name == 'releases'
    else None
)
_worker = contextvars.ContextVar('market_worker', default=None)


@contextlib.contextmanager
def worker(directory, credentials):
    token = _worker.set((directory, credentials))
    try:
        yield
    finally:
        _worker.reset(token)


def method_key(provider, credentials, url):
    parts = urlsplit(url)
    path = re.sub(r'^/v[0-9]+/posting/(fbs|fbo)/list$', r'/posting/\1/list', parts.path)
    path = re.sub(r'^(/api/v1/supplies)/[0-9]+(?=/|$)', r'\1/{supply}', path)
    path = re.sub(r'/tasks/[^/]+/', '/tasks/{task}/', path)
    path = re.sub(r'^/api/client/statistics/(?!report$)[^/]+$', '/api/client/statistics/{task}', path)
    if parts.hostname == 'feedbacks-api.wildberries.ru':
        path = '/api/v1/feedbacks'
    # There is one WB vault per portal. Token rotation must respect the same deadline.
    account = 'cabinet' if provider == 'wb' else str(credentials.get('client_id') or 'cabinet')
    if account.isascii() and account.isdigit():
        account = account.lstrip('0') or '0'
    return json.dumps([provider, account, parts.hostname, path], ensure_ascii=True, separators=(',', ':'))


class MethodLimited(finance_gate.GateError, finance_gate.KnownProviderResponseError):
    """No HTTP request was sent by this attempt. Retain its own method deadline."""


class AuthorizationRequired(MethodLimited):
    """A previous Ozon 401 blocks this key until its credentials change."""


class _KnownScopeFailure(finance_gate.KnownProviderResponseError):
    """Keep uncertainty on the method without blocking unrelated account reads."""
    def __init__(self, original):
        self.original = original


class _LeasedResponse:
    """Keep the account semaphore until the response body is closed."""
    def __init__(self, response, lease, observe=None, *, act_wait=0):
        self.response, self.lease, self.observe = response, lease, observe
        self.act_wait = act_wait
        self.observed = False

    def _record(self, outcome):
        if self.observe is not None and not self.observed:
            self.observed = True
            try:
                self.observe(outcome)
            except (OSError, sqlite3.Error, ValueError, finance_gate.GateError):
                pass

    def __getattr__(self, name):
        return getattr(self.response, name)

    def __enter__(self):
        try:
            return self.response.__enter__()
        except BaseException:
            self.lease.close()
            self._record("transport_error")
            raise

    def __exit__(self, *exc):
        try:
            return self.response.__exit__(*exc)
        finally:
            self.lease.close()
            self._record("success" if not exc[0] else
                         "provider_response_invalid" if isinstance(exc[1], finance_gate.ProviderResponseInvalid)
                         else "transport_error")

    def close(self):
        try:
            self.response.close()
        finally:
            self.lease.close()
            self._record("success")


def _event_context(req):
    """Extract only bounded identifiers from an acceptance request body."""
    runtime = sys.modules.get('ozon_act_runtime')
    task = runtime.task_id() if runtime is not None else None
    order = supply = None
    data = getattr(req, 'data', None)
    if task and isinstance(data, bytes) and len(data) <= 4096:
        try:
            body = json.loads(data)
            if isinstance(body, dict):
                order, supply = body.get('order_id'), body.get('supply_id')
        except (ValueError, UnicodeError):
            pass
    return {'task': task, 'order_id': order, 'supply_id': supply}


def _correlation(headers):
    for name in ('X-O3-Trace-Id', 'X-Request-Id', 'X-Ozon-Request-Id', 'X-Trace-Id'):
        value = finance_gate._single_header(headers, name)
        if value is not None:
            return value
    return None


def _analytics_slot(directory, credentials, *, read_recovery=False):
    # Preserve the existing credential-scoped report records and include their
    # previous requests in the seller-wide rolling 24 hour window after upgrade.
    folder = Path(directory).parent / '.market-reports'
    folder.mkdir(mode=0o700, exist_ok=True)
    account = str(credentials['client_id']).lstrip('0') or '0'
    stable = hashlib.sha256(('analytics-seller-v1:' + account).encode()).hexdigest()
    original = hashlib.sha256(json.dumps(['ozon', credentials], ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    with contextlib.closing(sqlite3.connect(folder / 'reports.db', timeout=1)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS analytics_requests(scope TEXT NOT NULL, at REAL NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS analytics_window(scope TEXT NOT NULL, boot TEXT NOT NULL,'
                   ' wall REAL NOT NULL, mono REAL NOT NULL)')
        now, mono, boot = finance_gate.time.time(), finance_gate.time.monotonic(), finance_gate._boot_identity()
        # Older rows carry only a wall-clock timestamp. Anchor them once, conservatively,
        # to the current boot. They must not disappear on either a reboot or a clock jump.
        old = db.execute('SELECT 1 FROM analytics_requests WHERE scope IN (?,?) LIMIT 50',
                         (stable, original)).fetchall()
        if old:
            db.executemany('INSERT INTO analytics_window VALUES(?,?,?,?)', [(stable, boot, now, mono)] * len(old))
            db.execute('DELETE FROM analytics_requests WHERE scope IN (?,?)', (stable, original))
        db.execute('DELETE FROM analytics_window WHERE scope=? AND wall<=? AND '
                   '((boot=? AND mono<=?) OR (boot<>? AND ?>=86400))',
                   (stable, now - 86400, boot, mono - 86400, boot, mono))
        remaining = [max(wall + 86400 - now, (start if anchor == boot else 0) + 86400 - mono)
                     for anchor, wall, start in db.execute('SELECT boot,wall,mono FROM analytics_window WHERE scope=?',
                                                          (stable,))]
        if len(remaining) < 50:
            db.execute('INSERT INTO analytics_window VALUES(?,?,?,?)', (stable, boot, now, mono))
    # Commit a legacy import even when it fills the entire window.
    if len(remaining) >= 50:
        delay = max(1, math.ceil(sorted(remaining)[len(remaining) - 50]))
        if read_recovery:
            raise MethodLimited('cooldown',delay)
        raise urllib.error.HTTPError('', 429, 'Analytics daily limit', {'Retry-After': str(delay)}, None)


def request(directory, provider, credentials, req, send, *, before_send=None, read_recovery=False):
    if BOOTSTRAP_HOLD is not None:
        try:
            BOOTSTRAP_HOLD.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            raise finance_gate.GateError('storage_unavailable') from None
        else:
            raise MethodLimited('busy', 1)
    if not directory or not os.path.isabs(directory):
        raise finance_gate.GateError('storage_unavailable')
    url = req.full_url
    account = None
    act_method = None
    request_started, network_sent = time.time(), False
    event_context = {}
    if provider == 'ozon' and urlsplit(url).hostname == 'api-seller.ozon.ru':
        import ozon_account_quota
        candidate = ozon_account_quota.Quota(directory, credentials, activate=True)
        account = candidate if candidate.enabled else None
        if account is not None:
            if urlsplit(url).path in ozon_account_quota.ACT_METHODS:
                act_method = urlsplit(url).path
            event_context = _event_context(req)

    def observe(outcome, *, status=None, headers=None, retry_after=None, source='ozon'):
        if account is not None:
            try:
                account.observe(url, outcome, status=status, started=request_started,
                                retry_after=retry_after, correlation_id=_correlation(headers),
                                source=source, network_attempt=network_sent, **event_context)
            except (OSError, sqlite3.Error, ValueError, finance_gate.GateError):
                pass

    def limited(wait):
        if wait is None:
            raise MethodLimited('retry_time_unknown')
        if wait > 0:
            raise MethodLimited('cooldown', wait)

    def prepare():
        if before_send is not None:
            before_send()
        if provider == 'ozon' and urlsplit(url).path == '/v1/analytics/data':
            _analytics_slot(directory, credentials, read_recovery=read_recovery)
        if account is not None:
            limited(account.reserve())

    def open_http():
        nonlocal request_started, network_sent
        try:
            request_started, network_sent = time.time(), True
            return send()
        except urllib.error.HTTPError as exc:
            exc.provider_replied = True
            if account is not None and exc.code == 429 and exc.headers is not None:
                # Capture the actual provider hint before any local fallback
                # or account pacing is applied to the effective retry time.
                exc.ozon_provider_delay = ozon_account_quota.retry_delay(exc.headers, time.time(), fallback=None)
                # finance_gate's durable file also needs the provider deadline
                # when an HTTP-date arrives without a Date header. Its normal
                # parser remains unchanged for financial operations.
                parsed, _ = finance_gate.parse_retry_after(exc.headers)
                if parsed is None:
                    delay = ozon_account_quota.retry_delay(exc.headers, time.time())
                    if delay <= finance_gate.MAX_RETRY_SECONDS:
                        if 'Retry-After' in exc.headers:
                            del exc.headers['Retry-After']
                        exc.headers['Retry-After'] = str(delay)
            if provider == 'wb' and exc.code == 429 and exc.headers is not None and 'Retry-After' not in exc.headers:
                retry = finance_gate._single_header(exc.headers, 'X-Ratelimit-Retry')
                if isinstance(retry, str) and retry.isascii() and retry.isdigit() and len(retry) < 10:
                    exc.headers['Retry-After'] = retry
            raise

    root = str(Path(directory).parent / '.market-method-gates')
    try:
        key=method_key(provider,credentials,url)
        # Keep method-specific Retry-After across releases. Serialize sending to a
        # seller host, without sharing one method's deadline with unrelated methods.
        host_key=finance_gate._key(json.dumps(json.loads(key)[:3]))
        queue=finance_gate._root(str(Path(directory).parent/'.market-host-queues'))
        with contextlib.ExitStack() as lease:
            lease.enter_context(finance_gate._lock(queue,host_key))
            if account is not None:
                if account.authorization_blocked():
                    observe('local_limiter', source='local_limiter')
                    raise AuthorizationRequired('authorization_required')
                limited(account.check(acts=act_method is not None))
            try:
                secrets = (credentials.get('api_key'), credentials.get('api_token'), credentials.get('client_secret'))
                def method_request():
                    try:
                        return finance_gate.run(root,key,open_http,secrets,
                                                before_send=prepare,read_recovery=read_recovery)
                    except finance_gate.GateError as exc:
                        raise MethodLimited(exc.reason, exc.retry_after_seconds) from None
                    except urllib.error.HTTPError as exc:
                        if account is not None and not getattr(exc, 'provider_replied', False):
                            delay, _ = finance_gate.parse_retry_after(exc.headers)
                            exc.close()
                            raise MethodLimited('cooldown', delay) from None
                        raise
                    except Exception as exc:
                        # A method-specific uncertain write still needs its own
                        # fence. It must not prevent a separate confirming read.
                        if account is not None:
                            raise _KnownScopeFailure(exc) from None
                        raise
                try:
                    response = (finance_gate.run(root, 'ozon-account-v1:' + account.scope,
                                                 method_request, secrets, read_recovery=read_recovery)
                                if account is not None else method_request())
                except _KnownScopeFailure as exc:
                    raise exc.original from None
            except urllib.error.HTTPError as exc:
                if account is not None and exc.code == 401 and getattr(exc, 'provider_replied', False):
                    account.record_401()
                if account is not None and getattr(exc, 'provider_replied', False) and (
                        exc.code == 429 or exc.code in (500, 502, 503, 504) and
                        finance_gate._single_header(exc.headers, 'Retry-After') is not None):
                    delay = account.record_429(exc.headers, act_method=act_method if exc.code == 429 else None,
                                               provider_delay=getattr(exc, 'ozon_provider_delay', None))
                    if isinstance(delay, (int, float)) and math.isfinite(delay):
                        exc.retry_after_seconds = math.ceil(delay)
                if account is not None:
                    observe("provider_401" if exc.code == 401 else "provider_403" if exc.code == 403
                            else "provider_429" if exc.code == 429 else "provider_5xx" if exc.code >= 500 else "permanent_error",
                            status=exc.code, headers=exc.headers, retry_after=getattr(exc, 'retry_after_seconds', None))
                raise
            act_wait = 0
            if act_method and getattr(response, 'status', None) == 200:
                # A confirmed HTTP 200 ends the throttle streak for this
                # seller. Do this before releasing the shared host semaphore.
                try:
                    act_wait = account.act_success(act_method, getattr(response, 'headers', None))
                except BaseException:
                    response.close()
                    raise
            if hasattr(response, '__enter__') and hasattr(response, '__exit__'):
                return _LeasedResponse(response, lease.pop_all(),
                    (lambda outcome: observe(outcome, status=getattr(response, 'status', None),
                                             headers=getattr(response, 'headers', None))) if account is not None else None,
                    act_wait=act_wait)
            return response
    except finance_gate.GateError as exc:
        if exc.reason in ('busy', 'cooldown', 'retry_time_unknown'):
            if account is not None:
                observe("local_limiter", retry_after=exc.retry_after_seconds, source='local_limiter')
            raise MethodLimited(exc.reason, exc.retry_after_seconds) from None
        raise
    except urllib.error.HTTPError:
        raise
    except (TimeoutError, urllib.error.URLError) as exc:
        if isinstance(exc, finance_gate.LocalPreparationTimeout):
            network_sent = False
        observe('transport_error', source='ozon' if network_sent else 'local_limiter')
        raise


def legacy_open(opener, req, timeout):
    active = _worker.get()
    if active is None:
        # Pure projection callers may inject an opener without starting a worker.
        return opener.open(req, timeout=timeout)
    directory, credentials = active
    provider = 'wb' if 'api_token' in credentials else 'ozon'
    deadline = time.monotonic() + timeout
    def send():
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            raise finance_gate.LocalPreparationTimeout('Read deadline expired')
        return request(directory, provider, credentials, req,
                       lambda: opener.open(req, timeout=remaining), read_recovery=True)
    return retry_policy.read_request(send, deadline)
