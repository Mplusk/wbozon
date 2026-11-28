"""UNREVIEWED synthetic TLS provider for an isolated CI network namespace.

Never start on a production host. No real API keys or provider endpoints.
"""
import json
import os
import re
import ssl
import stat
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

OPENAI_KEY = 'sk-synthetic-openai-key-only'
GEMINI_KEY = 'synthetic-gemini-key-only'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # The URL and headers may contain credentials: never log them.
        pass

    def do_GET(self):
        host = self.headers.get('Host', '')
        parsed = urlsplit(self.path)
        mode = (self.server.fixture_root / 'mode').read_text(encoding='ascii').strip()
        if mode == 'hang':
            (self.server.fixture_root / 'hang-start').write_text('started', encoding='ascii')
            # Longer than the real request timeout, but still bounded if the
            # fixture's stop/cleanup is broken.
            time.sleep(12)
            (self.server.fixture_root / 'hang-finished').write_text('finished', encoding='ascii')
            return
        if mode not in ('ok', 'echo-error', 'echo-401'):
            self.send_error(400)
            return
        if host == 'api.openai.com' and parsed.path == '/v1/models' and not parsed.query:
            key = self.headers.get('Authorization', '')
            if key != 'Bearer ' + OPENAI_KEY:
                self.send_error(401)
                return
            provider = 'openai'
            response = {'data': [{'id': 'gpt-demo-alpha'}]}
        elif host == 'generativelanguage.googleapis.com' and parsed.path == '/v1beta/models':
            key = self.headers.get('x-goog-api-key', '')
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            if key != GEMINI_KEY or query not in ({'pageSize': ['100']},
                                                   {'pageSize': ['100'], 'pageToken': ['fixture-page-2']}):
                self.send_error(401)
                return
            provider = 'gemini'
            if 'pageToken' not in query:
                response = {'models': [{'name': 'models/gemini-demo-image'}],
                            'nextPageToken': 'fixture-page-2'}
            else:
                response = {'models': [{'name': 'models/veo-demo-video'}]}
        else:
            self.send_error(404)
            return
        if mode in ('echo-error', 'echo-401'):
            status, response = (429 if mode == 'echo-error' else 401), {'error': {'message': key}}
            # A fixed label proves the intended synthetic error was sent; no
            # URL, credential, request body or response body is recorded.
            with (self.server.fixture_root / 'events').open('a', encoding='ascii') as event:
                event.write(provider + ':' + str(status) + '\n')
        else:
            status = 200
        raw = json.dumps(response, separators=(',', ':')).encode('ascii')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    if (sys.platform != 'linux' or os.geteuid() != 0 or len(sys.argv) != 2
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('CATALOG_SYNTHETIC_STAGING') != '1'):
        raise RuntimeError('Disposable GitHub-hosted fixture required')
    if os.stat('/proc/self/ns/net').st_ino == os.stat('/proc/1/ns/net').st_ino:
        raise RuntimeError('Separate test network namespace required')
    root = Path(sys.argv[1])
    if (not root.is_absolute() or root.is_symlink() or root.parent.resolve() != Path('/var/lib')
            or not re.fullmatch(r'cf-catalog-tls-test-[0-9a-f]{32}', root.name)):
        raise RuntimeError('Invalid fixture path')
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('Invalid fixture directory')
    for name in ('cert.pem', 'key.pem', 'mode'):
        path = root / name
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or path.is_symlink():
            raise RuntimeError('Invalid fixture file')
    server = HTTPServer(('127.0.0.1', 443), Handler)
    server.fixture_root = root
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / 'cert.pem', root / 'key.pem')
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
