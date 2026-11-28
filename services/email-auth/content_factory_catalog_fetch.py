"""One bounded, isolated provider metadata call; no credentials in argv/env."""
import json
import os
import subprocess
import sys
from pathlib import Path

from content_factory_catalog_atomic import _valid_ids


def fetch(provider, key, *, timeout=20):
    if sys.platform != 'linux' or provider not in ('openai', 'gemini'):
        raise RuntimeError('Catalog unavailable')
    if not isinstance(key, str) or not 8 <= len(key) <= 2048 or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
        raise RuntimeError('Catalog unavailable')
    if type(timeout) not in (int, float) or not 1 <= timeout <= 20:
        raise RuntimeError('Catalog unavailable')
    helper = Path(__file__).resolve().with_name('content_factory_catalog_helper.py')
    payload = json.dumps({'provider': provider, 'key': key}, separators=(',', ':')).encode()
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, '-I', '-B', str(helper), str(os.getpid())],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, close_fds=True,
                                env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        try:
            output, _ = proc.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise RuntimeError('Catalog unavailable') from None
        if proc.returncode != 0 or len(output) > 524288:
            raise RuntimeError('Catalog unavailable')
        ids = json.loads(output)
        if not _valid_ids(ids, key): raise RuntimeError('Catalog unavailable')
        return ids
    except Exception:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate()
        raise RuntimeError('Catalog unavailable') from None
