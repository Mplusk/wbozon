"""Bounded provider-list child. Never access vault, n8n or argv credentials."""
import ctypes
import json
import os
import resource
import signal
import sys


def main():
    if sys.platform != 'linux' or len(sys.argv) != 2 or not sys.argv[1].isdigit(): return 2
    parent = int(sys.argv[1])
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent: return 2
    # -I deliberately excludes the release directory; only this fixed script's
    # directory is admitted, never cwd or environment-provided search paths.
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    from content_factory_model_catalog import discover
    from content_factory_catalog_atomic import _valid_ids
    raw = sys.stdin.buffer.read(4097)
    if len(raw) > 4096: return 2
    request = json.loads(raw)
    if not isinstance(request, dict) or set(request) != {'provider', 'key'}: return 2
    ids = discover(request['provider'], request['key'])
    if not _valid_ids(ids, request['key']): return 1
    result = json.dumps(ids, separators=(',', ':'), ensure_ascii=True).encode()
    if len(result) > 524288: return 1
    sys.stdout.buffer.write(result)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        # Provider/network errors may contain credentials. Never print them.
        raise SystemExit(1)
