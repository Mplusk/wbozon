"""Synthetic provider, substituted only in an ephemeral staging copy."""
import os
import time
from pathlib import Path

_SENTINEL = Path(__SENTINEL_PATH__)


def _safe_id(name, api_key):
    return isinstance(name, str) and isinstance(api_key, str)


def discover(provider, api_key):
    if provider != 'gemini' or api_key != 'synthetic-fixture-key':
        raise ValueError('Invalid synthetic request')
    _SENTINEL.write_text(str(os.getpid()), encoding='ascii')
    while True:
        time.sleep(1)
