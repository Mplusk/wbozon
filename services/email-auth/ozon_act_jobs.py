"""Durable, owner-bound queue for read-only Ozon acceptance reports."""
import base64
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time
import urllib.error

import finance_gate
import ozon_account_quota
import ozon_act_finance
import ozon_act_policy
import seller_views


PREFIX = "mcpact_"
LEASE_SECONDS = 155
HEARTBEAT_SECONDS = 35
MAX_RESULT_BYTES = 32 * 1024 * 1024
FILTERS = frozenset(("order_id", "supply_id", "article", "sku", "date_from", "date_to", "include_finance"))
ACTIVE = ("queued", "running", "waiting_rate_limit", "retry_scheduled")
WAITING = ("queued", "waiting_rate_limit", "retry_scheduled")
PRIORITIES = seller_views.ACT_PRIORITIES
DEFAULT_PRIORITY = PRIORITIES.index("normal")


class InvalidTask(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _progress_signature(result):
    progress = result.get("progress") if isinstance(result.get("progress"), dict) else {}
    fields = ("eligible_orders", "completed_orders", "partially_read_orders", "pending_orders", "failed_orders")
    items = result.get("items")
    snapshot = {"progress": {name: progress.get(name) for name in fields},
                "completed_supply_count": result.get("completed_supply_count"),
                "unresolved_product_rows": result.get("unresolved_product_rows"),
                "row_count": len(items) if isinstance(items, list) else None}
    finance = result.get("financial_reconciliation")
    if isinstance(finance, dict):
        snapshot["finance_windows"] = finance.get("completed_windows")
    return hashlib.sha256(_json(snapshot)).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _subject(value):
    if value is None:
        return hashlib.sha256(b"ozon-acceptance-local-bridge").hexdigest()
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise InvalidTask("Invalid report owner")
    return value


def _lease_live(value, now_mono, boot):
    if not isinstance(value, str):
        return False
    parts = value.split(":")
    if len(parts) != 3 or not re.fullmatch(r"[0-9a-f]{32}", parts[0]) or parts[1] != boot:
        return False
    try:
        started = float(parts[2])
    except ValueError:
        return False
    if not math.isfinite(started) or started < 0:
        return False
    return now_mono < started or now_mono - started < LEASE_SECONDS


class Store:
    @staticmethod
    def initialized(directory):
        if not directory or not os.path.isabs(directory):
            return False
        path = Path(directory).parent / ".market-reports" / "reports.db"
        if not path.is_file() or path.is_symlink():
            return False
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ozon_act_jobs'").fetchone() is not None

    def __init__(self, directory, credentials, cipher):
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
        self.scope = ozon_account_quota.account_id(credentials)
        api_key = credentials.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            raise finance_gate.GateError("storage_unavailable")
        self.credential = hashlib.sha256(api_key.encode()).hexdigest()
        self.cipher = cipher
        self.audit = ozon_account_quota.Quota(directory, credentials, activate=True)
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS ozon_act_jobs (
                    task TEXT PRIMARY KEY, scope TEXT NOT NULL, owner TEXT NOT NULL,
                    query_key TEXT NOT NULL, forced INTEGER NOT NULL, state TEXT NOT NULL,
                    due REAL NOT NULL, lease TEXT, lease_until REAL, created REAL NOT NULL,
                    updated REAL NOT NULL, version INTEGER NOT NULL, payload BLOB NOT NULL, result BLOB
                );
                CREATE INDEX IF NOT EXISTS ozon_act_jobs_due ON ozon_act_jobs(scope,state,due,created);
                CREATE INDEX IF NOT EXISTS ozon_act_jobs_query ON ozon_act_jobs(scope,owner,query_key,created);
                CREATE TABLE IF NOT EXISTS ozon_act_snapshots (
                    task TEXT NOT NULL, version INTEGER NOT NULL, created REAL NOT NULL, blob BLOB NOT NULL,
                    PRIMARY KEY(task,version)
                );
                CREATE TABLE IF NOT EXISTS ozon_act_heartbeat (scope TEXT PRIMARY KEY, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS ozon_act_checkpoints (
                    task TEXT PRIMARY KEY, updated REAL NOT NULL, blob BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ozon_act_progress (
                    task TEXT PRIMARY KEY, signature TEXT NOT NULL, updated REAL NOT NULL
                );
                -- Keep the original job row layout: older releases insert by position.
                -- A job created before this migration or during rollback defaults to normal.
                CREATE TABLE IF NOT EXISTS ozon_act_priority (
                    task TEXT PRIMARY KEY, level INTEGER NOT NULL CHECK (level IN (0,1,2))
                );
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=1)

    def _seal(self, task, field, value):
        raw = _json(value)
        if len(raw) > MAX_RESULT_BYTES:
            raise finance_gate.ProviderResponseTooLarge("Acceptance job exceeds storage bound")
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, raw, (task + ":" + field).encode())

    def _open(self, task, field, blob):
        return json.loads(self.cipher.decrypt(blob[:12], blob[12:], (task + ":" + field).encode()))

    def request(self, args, owner=None):
        seller_views.validate("ozon_supply_acts", args)
        owner = _subject(owner)
        args = dict(args)
        supplied = args.get("task_id")
        given = {key: str(args[key]) if key in ("order_id", "supply_id", "sku") else args[key]
                 for key in FILTERS if key in args}
        now = time.time()
        settings = ozon_act_policy.settings()
        set_priority = supplied is None
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if supplied is not None:
                if not isinstance(supplied, str) or not re.fullmatch(PREFIX + r"[0-9a-f]{32}", supplied):
                    raise InvalidTask("Unknown acceptance task")
                row = db.execute("SELECT task,scope,owner,query_key,forced,state,due,lease,lease_until,"
                                 "created,updated,version,payload,result FROM ozon_act_jobs "
                                 "WHERE task=? AND scope=? AND owner=?", (supplied, self.scope, owner)).fetchone()
                if row is None:
                    raise InvalidTask("Unknown acceptance task")
                payload = self._open(supplied, "payload", row[12])
                if any(payload["given"].get(k) != v for k, v in given.items()):
                    raise InvalidTask("Task belongs to another query")
                if args.get("force_refresh"):
                    raise InvalidTask("Start a new task to force refresh")
                if args.get("resume") is True and row[5] == "paused":
                    if db.execute("SELECT 1 FROM ozon_act_jobs WHERE scope=? AND owner=? AND query_key=? "
                                  "AND state IN ('queued','running','waiting_rate_limit','retry_scheduled') LIMIT 1",
                                  (self.scope, owner, row[3])).fetchone():
                        raise InvalidTask("An active task already exists for this query")
                    set_priority = True
                    payload["resume"] = True
                    payload["outer_attempts"] = 0
                    payload["finance_attempts"] = 0
                    db.execute("UPDATE ozon_act_jobs SET state='queued',due=?,updated=?,payload=? WHERE task=?",
                               (max(now, row[6]), now, self._seal(supplied, "payload", payload), supplied))
                    row = list(row)
                    row[5], row[6], row[10], row[12] = "queued", max(now, row[6]), now, self._seal(supplied, "payload", payload)
            else:
                if args.get("resume"):
                    raise InvalidTask("A paused task is required to resume")
                effective = dict(given)
                if not ({"order_id", "supply_id", "date_from"} & effective.keys()):
                    first, last = seller_views.period(effective)
                    effective.update(date_from=first.isoformat(), date_to=last.isoformat())
                query_key = hashlib.sha256(_json(effective)).hexdigest()
                forced = args.get("force_refresh") is True
                marks = ",".join("?" for _ in ACTIVE)
                row = db.execute(
                    "SELECT task,scope,owner,query_key,forced,state,due,lease,lease_until,created,updated,version,payload,result "
                    "FROM ozon_act_jobs WHERE scope=? AND owner=? AND query_key=? AND state IN (" + marks + ") "
                    "AND forced=? ORDER BY created LIMIT 1",
                    (self.scope, owner, query_key, *ACTIVE, int(forced))).fetchone()
                if row is None:
                    # Re-submitting filters (even with a new priority or force_refresh)
                    # must not silently reset an exhausted attempt budget. Only the
                    # newest generation can block a new query.
                    row = db.execute(
                        "SELECT task,scope,owner,query_key,forced,state,due,lease,lease_until,created,updated,version,payload,result "
                        "FROM ozon_act_jobs WHERE task=(SELECT task FROM ozon_act_jobs "
                        "WHERE scope=? AND owner=? AND query_key=? ORDER BY created DESC,rowid DESC LIMIT 1) "
                        "AND state='paused' AND (updated>=? OR due>?)",
                        (self.scope, owner, query_key, now - settings["retention_days"] * 86400, now)).fetchone()
                if row is None and not forced:
                    fresh = settings["complete_ttl"]
                    row = db.execute(
                        "SELECT task,scope,owner,query_key,forced,state,due,lease,lease_until,created,updated,version,payload,result "
                        "FROM ozon_act_jobs WHERE scope=? AND owner=? AND query_key=? AND state='completed' "
                        "AND updated>? ORDER BY updated DESC LIMIT 1",
                        (self.scope, owner, query_key, now - fresh)).fetchone()
                if row is None:
                    task = PREFIX + secrets.token_hex(16)
                    previous = (db.execute(
                        "SELECT task FROM ozon_act_jobs WHERE scope=? AND owner=? AND query_key=? "
                        "AND state='completed' ORDER BY updated DESC LIMIT 1",
                        (self.scope, owner, query_key)).fetchone() if forced else None)
                    payload = {"given": given, "query": effective, "key": base64.b64encode(os.urandom(32)).decode(),
                               "force_refresh": forced, "resume": False, "outer_attempts": 0, "finance_attempts": 0,
                               "previous_task": previous[0] if previous else None}
                    encrypted = self._seal(task, "payload", payload)
                    row = (task, self.scope, owner, query_key, int(forced), "queued", now, None, None,
                           now, now, 0, encrypted, None)
                    db.execute("INSERT INTO ozon_act_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
                    db.execute("INSERT INTO ozon_act_progress VALUES(?,?,?)", (task, "", now))
            # Priority is a local scheduling hint, never a query filter or provider
            # parameter. A poll by task_id is read-only even if it repeats the hint.
            if set_priority and "priority" in args and row[5] in ACTIVE:
                level = PRIORITIES.index(args["priority"])
                db.execute("INSERT INTO ozon_act_priority(task,level) VALUES(?,?) "
                           "ON CONFLICT(task) DO UPDATE SET level=excluded.level", (row[0], level))
            else:
                saved = db.execute("SELECT level FROM ozon_act_priority WHERE task=?", (row[0],)).fetchone()
                level = saved[0] if saved else DEFAULT_PRIORITY
            result = self._view(db, row, args, now)
            result["priority"] = PRIORITIES[level]
            if row[5] in WAITING:
                age = int(max(0, now - row[6]) // settings["priority_aging_seconds"])
                result["effective_priority"] = PRIORITIES[min(len(PRIORITIES) - 1, level + age)]
        if result.get('stale') is True:
            try:
                self.audit.observe('https://api-seller.ozon.ru/v1/supply-order/act/summary/get',
                                   'stale_cache', source='stale_cache', network_attempt=False,
                                   task=result.get('task_id'))
            except (OSError, sqlite3.Error, ValueError):
                pass
        return result

    def _view(self, db, row, args, now):
        task, _, owner, query_key, forced, state, due, lease, lease_until, _, _, version, payload_blob, blob = row
        cursor = args.get("cursor", args.get("offset", 0))
        filtered = args.get("discrepancies_only", False)
        if isinstance(cursor, str) and ":" in cursor:
            match = re.fullmatch(r"([0-9]{1,12}):([0-9]{1,9}):([01])", cursor)
            if not match or bool(int(match[3])) != filtered:
                raise InvalidTask("Invalid acceptance cursor")
            version, offset = int(match[1]), int(match[2])
            snapshot = db.execute("SELECT blob FROM ozon_act_snapshots WHERE task=? AND version=?",
                                  (task, version)).fetchone()
            if snapshot is None:
                raise InvalidTask("Expired acceptance cursor")
            blob = snapshot[0]
        else:
            if not str(cursor).isascii() or not str(cursor).isdecimal() or len(str(cursor)) > 9:
                raise InvalidTask("Invalid acceptance cursor")
            offset = int(cursor)
        result = self._open(task, "result", blob) if blob is not None else {
            "tool": "ozon_supply_acts", "items": [], "complete": False, "source_complete": False,
            "source_issues": [], "data_as_of": None, "read_only": True, "untrusted_data": True,
            "progress": {"eligible_orders": None, "completed_orders": 0, "partially_read_orders": 0,
                         "pending_orders": 0, "failed_orders": 0},
        }
        if forced and state in (*ACTIVE, "paused") and not result.get("items") and not (isinstance(cursor, str) and ":" in cursor):
            payload = self._open(task, "payload", payload_blob)
            previous_id = payload.get("previous_task")
            previous = db.execute("SELECT result FROM ozon_act_jobs WHERE task=? AND scope=? AND owner=? AND query_key=? "
                                  "AND state='completed'", (previous_id, self.scope, owner, query_key)).fetchone() if previous_id else None
            if previous and previous[0] is not None:
                old = self._open(previous_id, "result", previous[0])
                if old.get("source_complete") is True and isinstance(old.get("items"), list):
                    result.update(items=old["items"], data_as_of=old.get("data_as_of"),
                                  stale=True, stale_reason="refresh_not_yet_confirmed")
                    blob = self._seal(task, "result", result)
        provider_observed_at = result.get("observed_at")
        finance = result.get("financial_reconciliation")
        financial_issues = finance.get("source_issues") if isinstance(finance, dict) else []
        for entry in [result, *(result.get("source_issues") or []), *(financial_issues or [])]:
            if isinstance(entry, dict) and type(entry.get("http_status")) is int:
                entry["previous_http_status"] = entry["http_status"]
                entry["http_status"] = None
                if provider_observed_at:
                    entry["provider_observed_at"] = provider_observed_at
                if entry["previous_http_status"] == 429 and state in ACTIVE:
                    entry["reason"] = "local_limiter"
        items = result.get("items")
        if not isinstance(items, list):
            raise finance_gate.ProviderResponseInvalid("Invalid acceptance job result")
        if filtered:
            items = [item for item in items if item.get("difference") != 0 or item.get("reasons")]
        limit = args.get("limit", 50 if args.get("mode", "summary") == "summary" else 100)
        if args.get("mode", "summary") == "summary":
            limit = min(limit, 50)
        # Both arrays use the same offset and immutable snapshot. Continue even
        # when there are no readable acts but more service rows on the ledger.
        services = finance.get("items", []) if isinstance(finance, dict) else []
        if not isinstance(services, list):
            raise finance_gate.ProviderResponseInvalid("Invalid acceptance finance result")
        next_cursor = None
        if offset + limit < max(len(items), len(services)):
            if blob is None:
                raise finance_gate.ProviderResponseInvalid("Missing acceptance snapshot")
            db.execute("INSERT OR IGNORE INTO ozon_act_snapshots VALUES(?,?,?,?)", (task, version, now, blob))
            next_cursor = f"{version}:{offset + limit}:{int(filtered)}"
        if isinstance(finance, dict):
            more = offset + limit < len(services)
            coverage = finance.get("source_complete", finance.get("complete")) is True
            finance.update(items=services[offset:offset + limit], next_cursor=next_cursor if more else None,
                           source_complete=coverage, complete=coverage and not more)
        heartbeat = db.execute("SELECT updated FROM ozon_act_heartbeat WHERE scope=?", (self.scope,)).fetchone()
        scheduled = bool(heartbeat and 0 <= now - heartbeat[0] <= HEARTBEAT_SECONDS and state in ACTIVE)
        result.update(task_id=task, job_state=state, observed_at=_now(), items=items[offset:offset + limit],
                      next_cursor=next_cursor, confirmed_row_count=len(items), background_retry=scheduled,
                      complete=state == "completed" and result.get("source_complete") is True and next_cursor is None)
        if state in ACTIVE:
            result["status"] = "pending"
            result["retry_after_seconds"] = max(1, math.ceil(max(0, due - now)))
            if state != "running":
                result["next_attempt_at"] = ozon_act_policy.utc(max(now, due))
            else:
                result.pop("next_attempt_at", None)
            if not scheduled:
                result["reason"] = "scheduler_unavailable"
        elif state == "completed":
            result["status"] = "ready"
        else:
            result["status"] = "partial" if state in ("partial", "paused") else state
        return result

    def claim(self):
        now, mono, boot = time.time(), time.monotonic(), finance_gate._boot_identity()
        settings = ozon_act_policy.settings()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO ozon_act_heartbeat VALUES(?,?)", (self.scope, now))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ozon_request_events'").fetchone():
                event_cutoff = now - settings["event_retention_days"] * 86400
                db.execute("DELETE FROM ozon_request_events WHERE started<?", (event_cutoff,))
            cutoff = now - settings["retention_days"] * 86400
            expired = [row[0] for row in db.execute(
                "SELECT task FROM ozon_act_jobs WHERE scope=? AND state IN ('completed','partial','failed') "
                "AND updated<? LIMIT 100", (self.scope, cutoff))]
            for task in expired:
                db.execute("DELETE FROM ozon_act_snapshots WHERE task=?", (task,))
                db.execute("DELETE FROM ozon_act_checkpoints WHERE task=?", (task,))
                db.execute("DELETE FROM ozon_act_progress WHERE task=?", (task,))
                db.execute("DELETE FROM ozon_act_priority WHERE task=?", (task,))
                db.execute("DELETE FROM ozon_act_jobs WHERE task=?", (task,))
            # A compatible rollback can remove old jobs without knowing this
            # additive table. Reclaim any such records in bounded batches.
            db.execute("DELETE FROM ozon_act_progress WHERE task IN "
                       "(SELECT p.task FROM ozon_act_progress p LEFT JOIN ozon_act_jobs j ON j.task=p.task "
                       "WHERE j.task IS NULL LIMIT 100)")
            db.execute("DELETE FROM ozon_act_priority WHERE task IN "
                       "(SELECT p.task FROM ozon_act_priority p LEFT JOIN ozon_act_jobs j ON j.task=p.task "
                       "WHERE j.task IS NULL LIMIT 100)")
            running = db.execute("SELECT lease FROM ozon_act_jobs WHERE scope=? AND state='running'", (self.scope,)).fetchall()
            if any(_lease_live(row[0], mono, boot) for row in running):
                return None
            # Age only eligible time since the last due date. Every retry starts
            # afresh, so a bulk task cannot retain an age advantage forever.
            row = db.execute(
                "SELECT j.task,j.payload FROM ozon_act_jobs j LEFT JOIN ozon_act_priority p ON p.task=j.task "
                "WHERE j.scope=? AND j.state IN ('queued','waiting_rate_limit','retry_scheduled','running') "
                "AND j.due<=? ORDER BY MIN(?,COALESCE(p.level,?)+CAST((?-j.due)/? AS INTEGER)) DESC,"
                "j.due,j.created,j.rowid LIMIT 1",
                (self.scope, now, len(PRIORITIES) - 1, DEFAULT_PRIORITY, now, settings["priority_aging_seconds"])).fetchone()
            if row is None:
                return None
            lease = secrets.token_hex(16) + ":" + boot + ":" + repr(mono)
            db.execute("UPDATE ozon_act_jobs SET state='running',lease=?,lease_until=?,updated=? WHERE task=?",
                       (lease, now + LEASE_SECONDS, now, row[0]))
        return row[0], lease, self._open(row[0], "payload", row[1])

    def health(self):
        now = time.time()
        with closing(self._connect()) as db:
            counts = dict(db.execute("SELECT state,COUNT(*) FROM ozon_act_jobs WHERE scope=? GROUP BY state",
                                     (self.scope,)).fetchall())
            levels = dict(db.execute(
                "SELECT COALESCE(p.level,?),COUNT(*) FROM ozon_act_jobs j LEFT JOIN ozon_act_priority p ON p.task=j.task "
                "WHERE j.scope=? AND j.state IN ('queued','running','waiting_rate_limit','retry_scheduled') GROUP BY 1",
                (DEFAULT_PRIORITY, self.scope)).fetchall())
            row = db.execute("SELECT MIN(j.created),MIN(COALESCE(p.updated,j.updated)) "
                             "FROM ozon_act_jobs j LEFT JOIN ozon_act_progress p ON p.task=j.task "
                             "WHERE j.scope=? AND j.state IN ('queued','running','waiting_rate_limit','retry_scheduled')",
                             (self.scope,)).fetchone()
            heartbeat = db.execute("SELECT updated FROM ozon_act_heartbeat WHERE scope=?", (self.scope,)).fetchone()
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ozon_account_metrics'").fetchone()
            metrics = ([{"method": method, "outcome": outcome, "count": count}
                        for method, outcome, count in db.execute(
                            "SELECT method,outcome,count FROM ozon_account_metrics WHERE scope=? ORDER BY method,outcome",
                            (self.scope,))] if exists else [])
            recent_exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ozon_account_metric_minutes'").fetchone()
            recent = dict(db.execute("SELECT outcome,SUM(count) FROM ozon_account_metric_minutes "
                                     "WHERE scope=? AND minute>=? GROUP BY outcome",
                                     (self.scope, int(now // 60) - 15)).fetchall()) if recent_exists else {}
            auth_exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ozon_account_auth'").fetchone()
            auth = (db.execute("SELECT credential FROM ozon_account_auth WHERE scope=?", (self.scope,)).fetchone()
                    if auth_exists else None)
        active = sum(counts.get(state, 0) for state in ACTIVE)
        alive = bool(heartbeat and 0 <= now - heartbeat[0] <= HEARTBEAT_SECONDS)
        oldest = max(0, math.floor(now - row[0])) if row and row[0] is not None else 0
        settings = ozon_act_policy.settings()
        stalled = bool(active and row and row[1] is not None and now - row[1] >= settings["stall_seconds"])
        alerts = (["scheduler_unavailable"] if active and not alive else [])
        alerts += (["no_progress"] if stalled else [])
        alerts += (["queue_size"] if active >= settings["queue_alert"] else [])
        alerts += (["repeated_429"] if recent.get("provider_429", 0) >= settings["rate_alert"] else [])
        alerts += (["repeated_403"] if recent.get("provider_403", 0) >= settings["rate_alert"] else [])
        alerts += (["authorization_required"] if auth and auth[0] == self.credential else [])
        throttle = self.audit.act_status()
        if throttle.get("consecutive_429", 0) >= settings["rate_alert"]:
            alerts.append("act_throttling")
        return {"state_counts": counts, "active_jobs": active, "oldest_wait_seconds": oldest,
                "act_throttle": throttle,
                "active_by_priority": {name: levels.get(i, 0) for i, name in enumerate(PRIORITIES)},
                "scheduler": "available" if alive else "not_observed",
                "alerts": alerts, "last_15_minutes": recent, "request_metrics": metrics,
                "account_interval_seconds": self.audit.effective_interval()}

    def finish(self, task, lease, payload, result, state, due):
        if state not in ("completed", "partial", "paused", "waiting_rate_limit", "retry_scheduled", "failed"):
            raise ValueError("Invalid acceptance job state")
        now = time.time()
        encrypted_result = self._seal(task, "result", result)
        encrypted_payload = self._seal(task, "payload", payload)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                "UPDATE ozon_act_jobs SET state=?,due=?,lease=NULL,lease_until=NULL,updated=?,"
                "version=version+1,payload=?,result=? WHERE task=? AND scope=? AND lease=? AND state='running'",
                (state, due, now, encrypted_payload, encrypted_result, task, self.scope, lease)).rowcount
            if updated == 1:
                db.execute("INSERT INTO ozon_act_progress VALUES(?,?,?) "
                           "ON CONFLICT(task) DO UPDATE SET signature=excluded.signature,updated=excluded.updated "
                           "WHERE ozon_act_progress.signature<>excluded.signature",
                           (task, _progress_signature(result), now))
            return updated == 1

    def current_result(self, task, lease):
        with closing(self._connect()) as db:
            row = db.execute("SELECT result FROM ozon_act_jobs WHERE task=? AND scope=? AND lease=? AND state='running'",
                             (task, self.scope, lease)).fetchone()
        return self._open(task, "result", row[0]) if row and row[0] is not None else None

    def release(self, task, lease):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE ozon_act_jobs SET state='queued',lease=NULL,lease_until=NULL,due=?,updated=? "
                       "WHERE task=? AND scope=? AND lease=? AND state='running'",
                       (time.time() + 1, time.time(), task, self.scope, lease))


def _issue(exc):
    if isinstance(exc, finance_gate.ProviderResponseTooLarge):
        return {"status": "paused", "reason": "result_too_large", "http_status": None}, False, True
    if isinstance(exc, finance_gate.GateError):
        if exc.reason == "authorization_required":
            return {"status": "provider_access_denied", "reason": "authorization_required",
                    "http_status": None, "previous_http_status": 401}, False, True
        return {"status": "pending", "reason": "local_limiter", "http_status": None,
                "retry_after_seconds": exc.retry_after_seconds}, True, False
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        delay = getattr(exc, "retry_after_seconds", None)
        if code in (408, 429, 500, 502, 503, 504) and delay is None:
            delay = finance_gate.parse_retry_after(exc.headers)[0]
        exc.close()
        return {"status": "rate_limited" if code == 429 else "provider_error", "http_status": code,
                "retry_after_seconds": delay}, code in (408, 429, 500, 502, 503, 504), code in (401, 403)
    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
        return {"status": "provider_timeout" if isinstance(exc, TimeoutError) else "source_unavailable",
                "http_status": None}, True, False
    return {"status": "provider_response_invalid" if isinstance(exc, (ValueError, TypeError)) else "unavailable",
            "http_status": None}, False, False


def execute_claim(store, claim, dispatch):
    task, lease, payload = claim
    query = dict(payload["query"])
    if payload.get("resume"):
        query["resume"] = True
    try:
        result = dispatch(query, {"task": task, "key": payload["key"], "force_refresh": payload["force_refresh"]})
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            raise finance_gate.ProviderResponseInvalid("Invalid acceptance result")
        payload["outer_attempts"] = 0
        payload["resume"] = False
        finance = result.get("financial_reconciliation")
        if isinstance(finance, dict) and finance.get("status") == "pending":
            issues = finance.get("source_issues") if isinstance(finance.get("source_issues"), list) else []
            local = bool(issues) and all(x.get("reason") in ("local_limiter", "request_deadline")
                                        for x in issues if isinstance(x, dict))
            completed = finance.get("completed_windows")
            if type(completed) is int and completed > payload.get("finance_windows", 0):
                payload.update(finance_windows=completed, finance_attempts=0)
            if not local:
                payload["finance_attempts"] = payload.get("finance_attempts", 0) + 1
            attempts = payload.get("finance_attempts", 0)
            if attempts >= ozon_act_policy.settings()["attempts"]:
                result.update(job_state="paused", status="partial")
                result.setdefault("source_issues", []).append(
                    {"source": ozon_act_finance.SOURCE, "status": "paused",
                     "reason": "retry_budget_exhausted", "retryable": True})
            elif not local:
                delay = ozon_act_policy.next_delay(max(1, attempts), result.get("retry_after_seconds"))
                result["retry_after_seconds"] = delay
        elif isinstance(finance, dict) and finance.get("complete") is True:
            payload["finance_attempts"] = 0
        if result.get("job_state") == "paused":
            issues = result.get("source_issues") if isinstance(result.get("source_issues"), list) else []
            waits = [x.get("retry_after_seconds") for x in [result, *issues] if isinstance(x, dict)]
            delay = max([0] + [n for n in waits if type(n) is int and n >= 0])
            state, due = "paused", time.time() + delay
        elif result.get("status") == "pending":
            issues = result.get("source_issues") if isinstance(result.get("source_issues"), list) else []
            waits = [x.get("retry_after_seconds") for x in [result, *issues] if isinstance(x, dict)]
            delay = max([1] + [n for n in waits if type(n) is int and n >= 0])
            limited = any(x.get("status") == "rate_limited" or x.get("reason") == "local_limiter"
                          or x.get("http_status") == 429 or x.get("previous_http_status") == 429
                          for x in issues if isinstance(x, dict))
            state, due = ("waiting_rate_limit" if limited else "retry_scheduled"), time.time() + delay
        elif result.get("source_complete") is True:
            state, due = "completed", time.time()
        else:
            state, due = "partial", time.time()
    except Exception as exc:
        issue, retryable, access = _issue(exc)
        local = issue.get("reason") == "local_limiter"
        payload["outer_attempts"] = payload.get("outer_attempts", 0) + (0 if local else 1)
        exhausted = payload["outer_attempts"] >= ozon_act_policy.settings()["attempts"]
        if access or exhausted:
            state = "paused"
            if issue.get("reason") != "result_too_large":
                issue.update(reason="provider_access_denied" if access else "retry_budget_exhausted")
            minimum = issue.get("retry_after_seconds")
            due = time.time() + (minimum if type(minimum) is int and minimum > 0 else 0)
        elif retryable:
            minimum = issue.get("retry_after_seconds")
            minimum = minimum if type(minimum) in (int, float) and minimum >= 0 else None
            delay = (max(1, math.ceil(minimum or 1)) if local else
                     ozon_act_policy.next_delay(max(1, payload["outer_attempts"]), minimum))
            state, due = ("waiting_rate_limit" if local or issue.get("http_status") == 429 else "retry_scheduled"), time.time() + delay
        else:
            state, due = "failed", time.time()
        previous = store.current_result(task, lease)
        result = dict(previous) if isinstance(previous, dict) else {
            "tool": "ozon_supply_acts", "items": [], "data_as_of": None, "read_only": True, "untrusted_data": True}
        result.update(status="pending" if state in ACTIVE else "partial",
                      source_issues=[issue], complete=False, source_complete=False)
    try:
        return store.finish(task, lease, payload, result, state, due)
    except finance_gate.ProviderResponseTooLarge:
        # A worker must not repeatedly refetch an unpersistable result. Keep a
        # bounded prefix of the previous saved rows and require operator action.
        previous = store.current_result(task, lease) or {}
        saved_rows = previous.get("items") if isinstance(previous.get("items"), list) else []
        fallback = {"tool": "ozon_supply_acts", "items": saved_rows,
                    "data_as_of": previous.get("data_as_of"), "read_only": True,
                    "untrusted_data": True, "status": "partial", "complete": False,
                    "source_complete": False,
                    "source_issues": [{"status": "paused", "reason": "result_too_large", "http_status": None}]}
        while saved_rows and len(_json(fallback)) > MAX_RESULT_BYTES:
            saved_rows = saved_rows[:len(saved_rows) // 2]
            fallback["items"] = saved_rows
        return store.finish(task, lease, payload, fallback, "paused", time.time())


def tick(store, dispatch, *, spawn=True):
    claim = store.claim()
    if claim is None:
        return {"status": "idle"}
    if not spawn:
        execute_claim(store, claim, dispatch)
        return {"status": "processed"}
    thread = threading.Thread(target=execute_claim, args=(store, claim, dispatch), name="ozon-acceptance-job", daemon=True)
    try:
        thread.start()
    except BaseException:
        store.release(claim[0], claim[1])
        raise
    return {"status": "scheduled"}
