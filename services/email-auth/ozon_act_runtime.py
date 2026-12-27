"""Private worker context and encrypted, per-job acceptance checkpoints."""
from contextlib import contextmanager
from contextvars import ContextVar
import base64
import json
import os
from pathlib import Path
import re
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import finance_gate


_current = ContextVar("ozon_acceptance_job", default=None)
MAX_CHECKPOINT = 32 * 1024 * 1024


@contextmanager
def worker(task, encoded_key, force_refresh=False):
    if (not isinstance(task, str) or not re.fullmatch(r"mcpact_[0-9a-f]{32}", task)
            or not isinstance(encoded_key, str) or type(force_refresh) is not bool):
        raise ValueError("Invalid acceptance worker context")
    try:
        key = base64.b64decode(encoded_key, validate=True)
    except ValueError:
        raise ValueError("Invalid acceptance worker context") from None
    if len(key) != 32:
        raise ValueError("Invalid acceptance worker context")
    token = _current.set((task, key, force_refresh))
    try:
        yield
    finally:
        _current.reset(token)


def active():
    return _current.get() is not None


def task_id():
    value = _current.get()
    return value[0] if value else None


def refresh():
    value = _current.get()
    return bool(value and value[2])


@contextmanager
def checkpoint(wire, name, args):
    current = _current.get()
    if current is None:
        with wire.progress(name, args) as legacy:
            yield legacy
        return
    task, key, _ = current
    cipher = AESGCM(key)
    locks = finance_gate._root(str(Path(wire.gate_dir).parent / ".ozon-act-checkpoint-locks"))
    with finance_gate._lock(locks, finance_gate._key(task)):
        with wire.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS ozon_act_checkpoints ("
                       "task TEXT PRIMARY KEY, updated REAL NOT NULL, blob BLOB NOT NULL)")
            row = db.execute("SELECT blob FROM ozon_act_checkpoints WHERE task=?", (task,)).fetchone()
        saved = json.loads(cipher.decrypt(row[0][:12], row[0][12:], task.encode())) if row else {}

        def save(value, _ttl):
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            if len(raw) > MAX_CHECKPOINT:
                raise finance_gate.ProviderResponseTooLarge("Acceptance checkpoint exceeds storage bound")
            nonce = os.urandom(12)
            blob = nonce + cipher.encrypt(nonce, raw, task.encode())
            with wire.db() as db:
                db.execute("INSERT OR REPLACE INTO ozon_act_checkpoints VALUES(?,?,?)", (task, time.time(), blob))

        yield saved, save
