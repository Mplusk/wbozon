"""Seller-wide, persistent pacing shared by Ozon Seller API readers.

The configured interval is a local precaution, not an Ozon quota. The
marketplace's Retry-After always wins, even when it exceeds local backoff.
"""
from contextlib import closing
from datetime import timezone
import email.utils
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

import finance_gate


ACT_METHODS = ("/v1/supply-order/act/summary/get", "/v1/supply-order/act/product/get")


def remaining_empty(headers):
    """Keep only a validated zero/nonzero signal, never arbitrary provider text."""
    value = finance_gate._single_header(headers, "Ratelimit-Remaining")
    if value is None and isinstance(headers, dict):
        matches = [v for k, v in headers.items() if str(k).lower() == "ratelimit-remaining"]
        value = matches[0] if len(matches) == 1 else None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        return int(value) == 0
    return None


def account_id(credentials):
    client = credentials.get("client_id")
    if not isinstance(client, str) or not client or len(client) > 256:
        raise finance_gate.GateError("storage_unavailable")
    client = (client.lstrip("0") or "0") if client.isascii() and client.isdigit() else client
    return hashlib.sha256(("ozon-seller-quota-v1:" + client).encode()).hexdigest()


def configured_interval():
    raw = os.environ.get("MCP_OZON_ACCOUNT_INTERVAL", "0.1")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Invalid Ozon account interval") from None
    if not math.isfinite(value) or not 0.01 <= value <= 3600:
        raise ValueError("Invalid Ozon account interval")
    return value


def configured_burst():
    raw = os.environ.get("MCP_OZON_ACCOUNT_BURST", "10")
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= 1000:
        raise ValueError("Invalid Ozon account burst")
    return int(raw)


def configured_adaptive_max():
    base = configured_interval()
    raw = os.environ.get("MCP_OZON_ACCOUNT_BACKOFF_MAX", str(max(120, base)))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Invalid Ozon adaptive interval") from None
    if not math.isfinite(value) or not base <= value <= 3600:
        raise ValueError("Invalid Ozon adaptive interval")
    return value


def _enabled(directory, activate):
    """A sticky, private marker keeps account-wide limits active on rollback."""
    parent = str(Path(directory).parent)
    marker = Path(parent) / ".ozon-account-quota-v1"
    with finance_gate._lock(parent, ".ozon-account-quota-v1"):
        if not marker.exists() and not marker.is_symlink():
            if not activate:
                return False
            temporary = None
            try:
                fd, name = tempfile.mkstemp(prefix=".ozon-quota-stage-", dir=parent)
                temporary = Path(name)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(b"ozon-account-quota-v1\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, marker)
                temporary = None
                if os.name != "nt":
                    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(parent_fd)
                    finally:
                        os.close(parent_fd)
            except OSError:
                raise finance_gate.GateError("storage_unavailable") from None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        try:
            info = marker.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077) or
                    marker.read_bytes() != b"ozon-account-quota-v1\n"):
                raise ValueError()
        except (OSError, ValueError):
            raise finance_gate.GateError("storage_unavailable") from None
        return True


def _date(value):
    if not isinstance(value, str) or len(value) > 128 or "\r" in value or "\n" in value:
        return None
    try:
        stamp = email.utils.parsedate_to_datetime(value)
        return stamp.astimezone(timezone.utc).timestamp() if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def retry_delay(headers, now, *, fallback=60):
    """Return a positive delay; never shorten a valid provider deadline."""
    value = finance_gate._single_header(headers, "Retry-After")
    if isinstance(value, str) and len(value) <= 128:
        value = value.strip()
        if value.isascii() and value.isdigit():
            # Long values are kept as long waits; no local maximum truncates them.
            delay = int(value)
            if delay > 0:
                return delay
        target = _date(value)
        if target is not None:
            server = _date(finance_gate._single_header(headers, "Date"))
            seconds = max(target - now, target - server if server is not None else 0)
            if seconds > 0:
                return math.ceil(seconds)
    return fallback


class Quota:
    def __init__(self, directory, credentials, *, activate=True):
        if not directory or not os.path.isabs(directory):
            raise finance_gate.GateError("storage_unavailable")
        root = Path(directory).parent / ".market-reports"
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or
                os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
            raise finance_gate.GateError("storage_unavailable")
        self.path = root / "reports.db"
        if self.path.is_symlink():
            raise finance_gate.GateError("storage_unavailable")
        self.scope = account_id(credentials)
        import ozon_act_policy
        self.event_retention_days = ozon_act_policy._integer("MCP_OZON_EVENT_RETENTION_DAYS", 7, 1, 365)
        self.enabled = _enabled(directory, activate)
        self.secrets = tuple(v for k, v in credentials.items()
                             if k in ("api_key", "api_token", "client_secret") and isinstance(v, str) and v)
        api_key = credentials.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            raise finance_gate.GateError("storage_unavailable")
        self.credential = hashlib.sha256(api_key.encode()).hexdigest()

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("CREATE TABLE IF NOT EXISTS ozon_account_quota ("
                   "scope TEXT PRIMARY KEY, at_wall REAL NOT NULL, at_mono REAL NOT NULL, "
                   "boot TEXT NOT NULL, delay REAL NOT NULL, provider_cooldown INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_account_metrics ("
                   "scope TEXT NOT NULL, method TEXT NOT NULL, outcome TEXT NOT NULL, "
                   "count INTEGER NOT NULL, updated REAL NOT NULL, PRIMARY KEY(scope,method,outcome))")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_account_metric_minutes ("
                   "scope TEXT NOT NULL, method TEXT NOT NULL, outcome TEXT NOT NULL, "
                   "minute INTEGER NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(scope,method,outcome,minute))")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_account_bucket ("
                   "scope TEXT PRIMARY KEY, tokens REAL NOT NULL, at_wall REAL NOT NULL, "
                   "at_mono REAL NOT NULL, boot TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_account_adaptive ("
                   "scope TEXT PRIMARY KEY, interval REAL NOT NULL, successes INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_act_throttle ("
                   "scope TEXT PRIMARY KEY, at_wall REAL NOT NULL, at_mono REAL NOT NULL, boot TEXT NOT NULL, "
                   "delay REAL NOT NULL, streak INTEGER NOT NULL, method TEXT NOT NULL, "
                   "provider_delay INTEGER, remaining_empty INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_account_auth ("
                   "scope TEXT PRIMARY KEY, credential TEXT NOT NULL, observed REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS ozon_request_events ("
                   "event_id TEXT PRIMARY KEY, scope TEXT NOT NULL, method TEXT NOT NULL, "
                   "outcome TEXT NOT NULL, http_status INTEGER, started REAL NOT NULL, duration_ms INTEGER, "
                   "retry_after_seconds INTEGER, next_attempt_at REAL, correlation_id TEXT, task TEXT, "
                   "order_id TEXT, supply_id TEXT, source TEXT NOT NULL, network_attempt INTEGER NOT NULL, attempt INTEGER)")
        db.execute("CREATE INDEX IF NOT EXISTS ozon_request_events_time ON ozon_request_events(started)")
        db.execute("CREATE INDEX IF NOT EXISTS ozon_request_events_task ON ozon_request_events(scope,task,method,order_id,supply_id)")
        return db

    def observe(self, url, outcome, *, status=None, started=None, retry_after=None,
                correlation_id=None, task=None, order_id=None, supply_id=None, source="ozon", network_attempt=None):
        from urllib.parse import urlsplit
        path = urlsplit(url).path
        method = path if path in ACT_METHODS else "other"
        event_method = (path if re.fullmatch(r"/[A-Za-z0-9/_-]{1,180}", path) and
                        not any(secret in path for secret in self.secrets) else "other")
        # HTTP 408 is a transient provider timeout, not a permanent rejection.
        if type(status) is int and status == 408 and outcome == "permanent_error":
            outcome = "transport_error"
        if outcome not in ("success", "provider_401", "provider_403", "provider_429", "provider_5xx",
                           "permanent_error", "local_limiter", "transport_error", "provider_response_invalid",
                           "fresh_cache", "stale_cache"):
            raise ValueError("Invalid quota metric")
        if source not in ("ozon", "fresh_cache", "stale_cache", "local_limiter"):
            raise ValueError("Invalid request source")
        now = time.time()
        start = started if type(started) in (int, float) and math.isfinite(started) and 0 <= started <= now else now
        duration = max(0, min(2147483647, math.ceil((now - start) * 1000)))
        status = status if type(status) is int and 100 <= status <= 599 else None
        retry_after = retry_after if type(retry_after) is int and 0 <= retry_after <= 2147483647 else None
        if retry_after is not None and any(secret in str(retry_after) for secret in self.secrets):
            retry_after = None
        def safe(value, pattern):
            value = str(value) if type(value) is int else value
            if (not isinstance(value, str) or not re.fullmatch(pattern, value) or
                    any(secret in value for secret in self.secrets)):
                return None
            return value
        correlation_id = safe(correlation_id, r"[A-Za-z0-9._-]{1,128}")
        task = safe(task, r"mcpact_[0-9a-f]{32}")
        order_id = safe(order_id, r"[0-9]{1,32}")
        supply_id = safe(supply_id, r"[0-9]{1,32}")
        network = bool(network_attempt) if network_attempt is not None else source == "ozon"
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO ozon_account_metrics VALUES(?,?,?,?,?) ON CONFLICT(scope,method,outcome) "
                       "DO UPDATE SET count=count+1,updated=excluded.updated",
                       (self.scope, method, outcome, 1, now))
            minute = int(now // 60)
            db.execute("INSERT INTO ozon_account_metric_minutes VALUES(?,?,?,?,?) "
                       "ON CONFLICT(scope,method,outcome,minute) DO UPDATE SET count=count+1",
                       (self.scope, method, outcome, minute, 1))
            db.execute("DELETE FROM ozon_account_metric_minutes WHERE minute<?", (minute - 7 * 24 * 60,))
            if outcome == "success" and network:
                adaptive = db.execute("SELECT interval,successes FROM ozon_account_adaptive WHERE scope=?",
                                      (self.scope,)).fetchone()
                if adaptive:
                    base, ceiling = configured_interval(), configured_adaptive_max()
                    interval, successes = self._adaptive_value(adaptive, base, ceiling)
                    successes += 1
                    if successes >= 5:
                        interval, successes = max(base, interval / 2), 0
                    db.execute("UPDATE ozon_account_adaptive SET interval=?,successes=? WHERE scope=?",
                               (interval, successes, self.scope))
            elif network:
                db.execute("UPDATE ozon_account_adaptive SET successes=0 WHERE scope=?", (self.scope,))
            attempt = None
            if network and task:
                attempt = 1 + db.execute("SELECT COUNT(*) FROM ozon_request_events WHERE "
                    "scope=? AND task=? AND method=? AND order_id IS ? AND supply_id IS ? AND network_attempt=1",
                    (self.scope, task, event_method, order_id, supply_id)).fetchone()[0]
            event = db.execute("INSERT INTO ozon_request_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (os.urandom(16).hex(), self.scope, event_method, outcome, status, start, duration,
                        retry_after, now + retry_after if retry_after is not None else None,
                        correlation_id, task, order_id, supply_id, source, int(network), attempt))
            retention = self.event_retention_days * 86400
            db.execute("DELETE FROM ozon_request_events WHERE started<?", (now - retention,))
            if event.lastrowid % 128 == 0:
                db.execute("DELETE FROM ozon_request_events WHERE rowid IN (SELECT rowid FROM ozon_request_events "
                           "ORDER BY started DESC LIMIT -1 OFFSET 100000)")

    def authorization_blocked(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT credential FROM ozon_account_auth WHERE scope=?", (self.scope,)).fetchone()
            if row and row[0] != self.credential:
                db.execute("DELETE FROM ozon_account_auth WHERE scope=?", (self.scope,))
                return False
            return bool(row)

    def record_401(self):
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO ozon_account_auth VALUES(?,?,?)",
                       (self.scope, self.credential, time.time()))

    @staticmethod
    def _remaining(row, now, mono, boot):
        if not row:
            return 0.0
        wall, started, previous_boot, delay = row
        # On reboot, keep at least the portion not yet safely elapsed according
        # to the new monotonic clock; a forward wall-clock jump cannot shorten it.
        monotonic_wait = (started + delay - mono if previous_boot == boot and mono >= started
                          else delay - mono)
        return max(0.0, wall + delay - now, monotonic_wait)

    def check(self, *, acts=False):
        now, mono, boot = time.time(), time.monotonic(), finance_gate._boot_identity()
        with closing(self._connect()) as db:
            row = db.execute("SELECT at_wall,at_mono,boot,delay,provider_cooldown FROM ozon_account_quota WHERE scope=?",
                             (self.scope,)).fetchone()
            group = db.execute("SELECT at_wall,at_mono,boot,delay FROM ozon_act_throttle WHERE scope=?",
                               (self.scope,)).fetchone() if acts else None
        wait = max(self._remaining(row[:4] if row and row[4] else None, now, mono, boot),
                   self._remaining(group, now, mono, boot))
        return None if not math.isfinite(wait) else max(0, math.ceil(wait))

    def act_status(self):
        import ozon_act_policy
        now, mono, boot = time.time(), time.monotonic(), finance_gate._boot_identity()
        with closing(self._connect()) as db:
            row = db.execute("SELECT at_wall,at_mono,boot,delay,streak,method,provider_delay,remaining_empty "
                             "FROM ozon_act_throttle WHERE scope=?", (self.scope,)).fetchone()
        if not row:
            return {"status": "not_observed"}
        wait = self._remaining(row[:4], now, mono, boot)
        return {"status": "cooldown" if wait else "eligible",
                "last_observed_at": ozon_act_policy.utc(row[0]), "last_method": row[5],
                "consecutive_429": row[4], "last_http_status": 429 if row[4] else 200,
                "provider_retry_after_seconds": row[6],
                "ratelimit_remaining_zero": None if row[7] is None else bool(row[7]),
                "group_wait_seconds": math.ceil(wait) if math.isfinite(wait) else None,
                "group_not_before": ozon_act_policy.utc(now + wait) if wait else None}

    def _pace_acts(self, db, method, now, mono, boot, *, rejected, empty, provider_delay=None, delay=0):
        """One persisted backoff for both act methods and all jobs of the seller."""
        import ozon_act_policy
        cfg = ozon_act_policy.settings()
        floor, ceiling = cfg["throttle_base"], cfg["throttle_max"]
        prior = db.execute("SELECT at_wall,at_mono,boot,delay,streak FROM ozon_act_throttle WHERE scope=?",
                           (self.scope,)).fetchone()
        streak = 0
        if rejected:
            if prior:
                streak = prior[4]
            else:
                # On upgrade inherit recent actual denials, stopping at a real
                # success. Cached reads and unrelated methods never reset this.
                history = db.execute("SELECT outcome FROM ozon_request_events WHERE scope=? AND started>=? "
                                     "AND method IN (?,?) AND network_attempt=1 AND outcome IN ('success','provider_429') "
                                     "ORDER BY started DESC,rowid DESC LIMIT 20", (self.scope, now - 86400, *ACT_METHODS))
                for (outcome,) in history:
                    if outcome == "success":
                        break
                    streak += 1
            streak += 1
            if streak > 1:
                delay = max(delay, ozon_act_policy.next_delay(streak, config={
                    "base_delay": floor, "min_delay": floor, "max_delay": ceiling}))
        if empty is True:
            delay = max(delay, floor)
        if prior:
            delay = max(delay, self._remaining(prior[:4], now, mono, boot))
        if (type(provider_delay) is not int or not 0 <= provider_delay <= finance_gate.MAX_RETRY_SECONDS or
                any(secret in str(provider_delay) for secret in self.secrets)):
            provider_delay = None
        db.execute("INSERT OR REPLACE INTO ozon_act_throttle VALUES(?,?,?,?,?,?,?,?,?)",
                   (self.scope, now, mono, boot, float(delay), streak, method, provider_delay, empty))
        return delay

    def act_success(self, method, headers):
        if method not in ACT_METHODS:
            raise ValueError("Unknown act method")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._pace_acts(db, method, time.time(), time.monotonic(), finance_gate._boot_identity(),
                                   rejected=False, empty=remaining_empty(headers))

    @staticmethod
    def _adaptive_value(row, base, ceiling):
        interval, successes = row
        if (type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0 or
                type(successes) is not int or not 0 <= successes < 5):
            raise finance_gate.GateError("storage_unavailable")
        return min(ceiling, max(base, interval)), successes

    def effective_interval(self):
        base, ceiling = configured_interval(), configured_adaptive_max()
        with closing(self._connect()) as db:
            row = db.execute("SELECT interval,successes FROM ozon_account_adaptive WHERE scope=?",
                             (self.scope,)).fetchone()
        return self._adaptive_value(row, base, ceiling)[0] if row else base

    def reserve(self):
        now, mono, boot = time.time(), time.monotonic(), finance_gate._boot_identity()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT at_wall,at_mono,boot,delay FROM ozon_account_quota WHERE scope=?",
                             (self.scope,)).fetchone()
            wait = self._remaining(row, now, mono, boot)
            if wait > 0:
                return None if not math.isfinite(wait) else max(1, math.ceil(wait))
            base, ceiling = configured_interval(), configured_adaptive_max()
            adaptive = db.execute("SELECT interval,successes FROM ozon_account_adaptive WHERE scope=?",
                                  (self.scope,)).fetchone()
            interval = self._adaptive_value(adaptive, base, ceiling)[0] if adaptive else base
            capacity = 1 if interval > base else configured_burst()
            bucket = db.execute("SELECT tokens,at_wall,at_mono,boot FROM ozon_account_bucket WHERE scope=?",
                                (self.scope,)).fetchone()
            if bucket is None:
                tokens = float(capacity)
            else:
                previous, wall, started, previous_boot = bucket
                if previous_boot == boot:
                    elapsed = max(0, mono - started)
                else:
                    elapsed = min(max(0, now - wall), mono)
                tokens = min(float(capacity), previous + elapsed / interval)
            if tokens < 1:
                return max(1, math.ceil((1 - tokens) * interval))
            db.execute("INSERT OR REPLACE INTO ozon_account_bucket VALUES(?,?,?,?,?)",
                       (self.scope, tokens - 1, now, mono, boot))
        return 0

    def record_429(self, headers, *, act_method=None, provider_delay=None):
        now, mono, boot = time.time(), time.monotonic(), finance_gate._boot_identity()
        delay = retry_delay(headers, now)
        base, ceiling = configured_interval(), configured_adaptive_max()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            adaptive = db.execute("SELECT interval,successes FROM ozon_account_adaptive WHERE scope=?",
                                  (self.scope,)).fetchone()
            if adaptive:
                previous, _ = self._adaptive_value(adaptive, base, ceiling)
                interval = min(ceiling, previous * 2)
            else:
                # A compatible older release may already have observed 429s.
                count = db.execute("SELECT COUNT(*) FROM ozon_request_events WHERE scope=? AND outcome=? "
                                   "AND network_attempt=1 AND started>=?",
                                   (self.scope, "provider_429", now - 86400)).fetchone()[0]
                interval = min(ceiling, base * 2 ** min(20, count + 1))
            db.execute("INSERT OR REPLACE INTO ozon_account_adaptive VALUES(?,?,0)", (self.scope, interval))
            # Discard the previous burst after provider throttling.
            db.execute("INSERT OR REPLACE INTO ozon_account_bucket VALUES(?,?,?,?,?)",
                       (self.scope, 0, now, mono, boot))
            row = db.execute("SELECT at_wall,at_mono,boot,delay FROM ozon_account_quota WHERE scope=?",
                             (self.scope,)).fetchone()
            delay = max(delay, interval, self._remaining(row, now, mono, boot))
            # Numeric credentials must never be persisted as a delay verbatim.
            if math.isfinite(delay) and any(secret in str(delay) for secret in self.secrets):
                start = max(math.ceil(delay), 60)
                delay = next((start + n for n in range(10000)
                              if not any(secret in str(start + n) for secret in self.secrets)), float("inf"))
            # SQLite stores REAL. Unrepresentably large values remain effectively
            # blocked, never replaced with a shorter ordinary retry interval.
            try:
                stored = math.nextafter(float(delay), math.inf)
            except OverflowError:
                stored = float("inf")
            db.execute("INSERT OR REPLACE INTO ozon_account_quota VALUES(?,?,?,?,?,?)",
                       (self.scope, now, mono, boot, stored, 1))
            if act_method in ACT_METHODS:
                delay = self._pace_acts(db, act_method, now, mono, boot, rejected=True,
                                        empty=remaining_empty(headers), provider_delay=provider_delay, delay=delay)
        return delay
