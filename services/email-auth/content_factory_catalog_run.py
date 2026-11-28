"""Bounded, fail-closed coordinator for one catalog refresh invocation.

No credentials or provider errors are returned. The provider subprocess and
SQLite operations are bounded in the usual case; an uninterruptible kernel
sleep still requires the service's stop and cgroup-empty restore barrier.
"""
import math
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from content_factory_catalog_fetch import fetch

_PROVIDERS = ('openai', 'gemini')
_MAX_SECONDS = 24.0


def run(atomic, *, clock=time.time, monotonic=time.monotonic, provider_fetch=fetch):
    """Attempt each configured provider at most once for a Moscow calendar day."""
    try:
        started = monotonic()
        if not isinstance(started, (int, float)) or not math.isfinite(started):
            return {'status': 'unavailable', 'providers': {}}
        instant = clock()
        if not isinstance(instant, (int, float)) or not math.isfinite(instant):
            return {'status': 'unavailable', 'providers': {}}
        local = datetime.fromtimestamp(instant, timezone.utc).astimezone(ZoneInfo('Europe/Moscow'))
        if local.hour < 3:
            return {'status': 'not_due', 'providers': {}}
        day = local.date().isoformat()
        results = {}
        deadline = started + _MAX_SECONDS
        previous_tick = started
        for provider in _PROVIDERS:
            claim = None
            tick = monotonic()
            if not isinstance(tick, (int, float)) or not math.isfinite(tick) or tick < previous_tick:
                results[provider] = 'unavailable'
                break
            previous_tick = tick
            remaining = deadline - tick
            if remaining < 1:
                results[provider] = 'deadline'
                break
            try:
                claim = atomic.claim(provider, day, ttl=25)
                if claim is None:
                    results[provider] = 'skipped'
                    continue
                tick = monotonic()
                if not isinstance(tick, (int, float)) or not math.isfinite(tick) or tick < previous_tick:
                    results[provider] = 'unavailable'
                    break
                previous_tick = tick
                remaining = deadline - tick
                if remaining < 1:
                    results[provider] = 'deadline'
                    break
                ids = provider_fetch(provider, claim.api_key, timeout=min(20.0, remaining))
                tick = monotonic()
                if (not isinstance(tick, (int, float)) or not math.isfinite(tick)
                        or tick < previous_tick or tick >= deadline):
                    results[provider] = 'deadline'
                    break
                previous_tick = tick
                results[provider] = 'refreshed' if atomic.finish(claim, ids) else 'unavailable'
            except Exception:
                # Never echo provider messages, secrets, HTTP bodies, or URLs.
                if claim is not None:
                    try:
                        tick = monotonic()
                        if isinstance(tick, (int, float)) and math.isfinite(tick) and previous_tick <= tick < deadline:
                            atomic.fail(claim)
                    except Exception:
                        pass
                results[provider] = 'unavailable'
        return {'status': 'attempted', 'providers': results}
    except Exception:
        return {'status': 'unavailable', 'providers': {}}
