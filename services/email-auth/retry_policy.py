"""Bounded exponential delays for repeatable provider reads."""
import math
import random
import contextlib
import contextvars
import time
import urllib.error

MAX_RETRIES = 3
_scheduled = contextvars.ContextVar("scheduled_provider_retry", default=False)


@contextlib.contextmanager
def scheduled_dispatch():
    token = _scheduled.set(True)
    try:
        yield
    finally:
        _scheduled.reset(token)


def transport_retries():
    return not _scheduled.get()


def next_delay(attempt, minimum=0, *, base=1.0, maximum=30.0, random_value=None):
    if type(attempt) is not int or not 0 <= attempt < MAX_RETRIES:
        return None
    if (type(minimum) not in (int,float) or not math.isfinite(minimum) or minimum < 0 or
            type(base) not in (int,float) or not math.isfinite(base) or base <= 0 or
            type(maximum) not in (int,float) or not math.isfinite(maximum) or maximum <= 0):
        raise ValueError("invalid retry parameters")
    jitter = random.random() if random_value is None else random_value
    if type(jitter) not in (int,float) or not 0 <= jitter <= 1:
        raise ValueError("invalid jitter")
    backoff = min(maximum, base * (2 ** attempt))
    if minimum >= maximum:
        return minimum
    delay = max(minimum, backoff) + min(maximum-backoff, backoff * 0.25 * jitter)
    return math.ceil(delay) if delay >= 1 else delay


def read_request(send, deadline):
    """Retry only definite transient provider responses for a known pure read."""
    import finance_gate
    for attempt in range(MAX_RETRIES + 1):
        try:
            return send()
        except urllib.error.HTTPError as exc:
            if not transport_retries() or exc.code not in (408, 429, 500, 502, 503, 504):
                raise
            has_header = exc.headers is not None and "Retry-After" in exc.headers
            if exc.code == 429:
                minimum = getattr(exc, "retry_after_seconds", None)
            else:
                minimum = finance_gate.parse_retry_after(exc.headers)[0] if has_header else 0
            if minimum is None:
                raise
            delay = next_delay(attempt, minimum)
            if delay is None or delay > 3 or time.monotonic() + delay + 0.3 >= deadline:
                raise
            exc.close()
            time.sleep(delay)
