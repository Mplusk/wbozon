"""Configurable retry policy for repeatable Ozon acceptance reads."""
from datetime import datetime, timezone
import math
import os
import random


def _integer(name, default, minimum, maximum):
    raw = os.environ.get(name, str(default))
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal():
        raise ValueError("Invalid Ozon retry configuration")
    value = int(raw)
    if not minimum <= value <= maximum:
        raise ValueError("Invalid Ozon retry configuration")
    return value


def settings():
    result = {
        "attempts": _integer("MCP_OZON_ACT_MAX_ATTEMPTS", 8, 1, 100),
        "base_delay": _integer("MCP_OZON_ACT_BACKOFF_BASE", 2, 1, 3600),
        "max_delay": _integer("MCP_OZON_ACT_BACKOFF_MAX", 120, 1, 86400),
        "min_delay": _integer("MCP_OZON_ACT_MIN_DELAY", 1, 1, 3600),
        "interval": _integer("MCP_OZON_ACT_INTERVAL", 2, 1, 3600),
        "throttle_base": _integer("MCP_OZON_ACT_THROTTLE_BASE", 60, 1, 86400),
        "throttle_max": _integer("MCP_OZON_ACT_THROTTLE_MAX", 3600, 1, 86400),
        "http_timeout": _integer("MCP_OZON_ACT_HTTP_TIMEOUT", 30, 1, 120),
        "complete_ttl": _integer("MCP_OZON_ACT_COMPLETE_TTL", 86400, 1, 604800),
        "active_ttl": _integer("MCP_OZON_ACT_ACTIVE_TTL", 600, 1, 86400),
        "empty_ttl": _integer("MCP_OZON_ACT_EMPTY_TTL", 300, 1, 86400),
        "retention_days": _integer("MCP_OZON_ACT_RETENTION_DAYS", 30, 1, 365),
        "event_retention_days": _integer("MCP_OZON_EVENT_RETENTION_DAYS", 7, 1, 365),
        "stall_seconds": _integer("MCP_OZON_ACT_STALL_SECONDS", 900, 60, 86400),
        "priority_aging_seconds": _integer("MCP_OZON_ACT_PRIORITY_AGING_SECONDS", 60, 1, 86400),
        "queue_alert": _integer("MCP_OZON_ACT_QUEUE_ALERT", 20, 1, 10000),
        "rate_alert": _integer("MCP_OZON_ACT_RATE_ALERT", 5, 1, 10000),
    }
    if result["max_delay"] < result["base_delay"] or result["throttle_max"] < result["throttle_base"]:
        raise ValueError("Invalid Ozon retry configuration")
    return result


def next_delay(attempt, retry_after=None, *, jitter=None, config=None):
    cfg = settings() if config is None else config
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Invalid Ozon retry attempt")
    if retry_after is not None and (type(retry_after) not in (int, float) or
                                    not math.isfinite(retry_after) or retry_after < 0):
        raise ValueError("Invalid provider delay")
    ratio = random.random() if jitter is None else jitter
    if type(ratio) not in (int, float) or not 0 <= ratio <= 1:
        raise ValueError("Invalid jitter")
    backoff = min(cfg["max_delay"], cfg["base_delay"] * 2 ** min(attempt - 1, 30))
    local = backoff * (0.5 + ratio * 0.5)
    return math.ceil(max(cfg["min_delay"], local, retry_after or 0))


def utc(timestamp):
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None
