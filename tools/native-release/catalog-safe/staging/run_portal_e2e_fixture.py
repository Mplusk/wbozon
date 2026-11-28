"""UNREVIEWED synthetic E2E, never run on a persistent/shared/production host.

Requires a disposable GitHub-hosted Linux VM, systemd, iproute2, openssl, curl,
and an isolated venv supplied via CATALOG_STAGING_PYTHON. No real credentials or
production data may be copied into the VM. This script is not an installer.
"""
import hashlib
import io
import json
import contextlib
import os
import re
import select
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo
from unittest.mock import patch


def command(args, *, timeout=30):
    # Never emit command lines, credentials, environment, or response bodies.
    return subprocess.run(args, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout,
                          env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}).stdout


def main():
    if (sys.platform != 'linux' or os.geteuid() != 0
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('CATALOG_SYNTHETIC_STAGING') != '1'):
        raise RuntimeError('Requires an explicitly enabled disposable GitHub-hosted VM')
    if datetime.now(ZoneInfo('Europe/Moscow')).hour < 3:
        raise RuntimeError('Fixture requires actual time after 03:00 Moscow')
    print('STAGE synthetic preflight', flush=True)
    workspace = Path(os.environ.get('GITHUB_WORKSPACE', '')).resolve(strict=True)
    python = Path(os.environ.get('CATALOG_STAGING_PYTHON', ''))
    if (not python.is_absolute() or not python.resolve(strict=True).is_file()
            or os.environ.get('CATALOG_STAGING_VENV_HASH_VERIFIED') != '1'):
        raise RuntimeError('Hash-verified synthetic venv Python required')
    # CI must build this venv with --require-hashes from the committed offline
    # lock; the environment flag is a workflow assertion, not proof by itself.
    command([str(python), '-I', '-B', '-c',
             'import cryptography,gunicorn; assert cryptography.__version__=="50.0.0"; assert gunicorn.__version__=="23.0.0"'])
    if not (workspace / '.git').exists(): raise RuntimeError('Synthetic checkout required')
    # Refuse exact paths used by a real portal BEFORE creating anything.
    fixed_absent = (Path('/run/systemd/system/3dprinta-portal.service'),
                    Path('/etc/systemd/system/3dprinta-portal.service'),
                    Path('/etc/3dprinta-model-catalog'), Path('/var/lib/3dprinta-portal'),
                    Path('/var/lib/private/3dprinta-portal'))
    for path in fixed_absent:
        if os.path.lexists(path): raise RuntimeError('Fixture destination already exists')
    state = command(['/usr/bin/systemctl', 'show', '3dprinta-portal.service',
                     '--property=LoadState', '--value']).decode().strip()
    if state != 'not-found': raise RuntimeError('Portal unit already exists')
    suffix = uuid.uuid4().hex
    net = 'cfportal-' + suffix[:14]
    portal_unit = '3dprinta-portal.service'
    timer_unit = 'cf-e2e-' + suffix[:12] + '.timer'
    trigger_unit = 'cf-e2e-' + suffix[:12] + '.service'
    units = (portal_unit, timer_unit, trigger_unit)
    descriptions = {name: 'synthetic-catalog-e2e-' + suffix + '-' + name for name in units}
    # DynamicUser=yes implies a private /tmp. Use dedicated root-owned
    # synthetic paths under trusted /var/lib, never the private host /tmp.
    for parent in (Path('/'), Path('/var'), Path('/var/lib')):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or parent.is_symlink() or info.st_uid != 0
                or info.st_mode & 0o022): raise RuntimeError('Untrusted fixture parent')
    app = Path('/var/lib') / ('cf-catalog-app-test-' + suffix)
    tls = Path('/var/lib') / ('cf-catalog-tls-test-' + suffix)
    app.mkdir(mode=0o755); tls.mkdir(mode=0o700)
    os.chmod(app, 0o755); os.chmod(tls, 0o700)
    for root, mode in ((app, 0o755), (tls, 0o700)):
        info = root.lstat()
        if (root.parent != Path('/var/lib') or root.is_symlink() or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != mode): raise RuntimeError('Invalid fixture root')
        (root / '.fixture-owner').write_text(suffix, encoding='ascii')
    host = None
    net_created = False
    mock = None
    mock_pidfd = None
    written_units = {}
    loaded = False
    safe_to_remove_units = False
    try:
        print('STAGE synthetic source and credentials', flush=True)
        # Copy ONLY tracked content from the selected exact checkout commit;
        # reject archive links/path escapes and oversized inputs.
        commit = command(['/usr/bin/git', '-c', 'safe.directory=' + str(workspace), '-C', str(workspace),
                          'rev-parse', 'HEAD']).strip().decode('ascii')
        if (not re.fullmatch(r'[0-9a-f]{40}', commit) or commit != os.environ.get('GITHUB_SHA')):
            raise RuntimeError('Unverified checkout revision')
        checkout = app / 'checkout'; checkout.mkdir(mode=0o755); os.chmod(checkout, 0o755)
        def public_dir(path):
            if not path.is_relative_to(checkout): raise RuntimeError('Invalid synthetic source directory')
            cursor = checkout
            for part in path.relative_to(checkout).parts:
                cursor = cursor / part
                cursor.mkdir(mode=0o755, exist_ok=True)
                info = cursor.lstat()
                if cursor.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
                    raise RuntimeError('Invalid synthetic source directory')
                os.chmod(cursor, 0o755)
        def extract(subtree, destination):
            archive = command(['/usr/bin/git', '-c', 'safe.directory=' + str(workspace), '-C', str(workspace),
                               'archive', commit + ':' + subtree])
            if len(archive) > 50 * 1024 * 1024: raise RuntimeError('Synthetic source too large')
            public_dir(destination)
            with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as bundle:
                for item in bundle:
                    path = PurePosixPath(item.name)
                    if (path.is_absolute() or not path.parts or '..' in path.parts or
                            not (item.isdir() or item.isfile()) or item.size > 5 * 1024 * 1024):
                        raise RuntimeError('Unsafe synthetic source archive')
                    dest = destination.joinpath(*path.parts)
                    if item.isdir():
                        public_dir(dest)
                        continue
                    public_dir(dest.parent)
                    source = bundle.extractfile(item)
                    if source is None: raise RuntimeError('Synthetic source unavailable')
                    data = source.read(item.size + 1)
                    if len(data) != item.size: raise RuntimeError('Invalid synthetic source')
                    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                    with os.fdopen(fd, 'wb') as output:
                        os.fchmod(output.fileno(), 0o644)
                        output.write(data)
        service = checkout / 'services/email-auth'
        native = checkout / 'tools/native-release'
        yandex = checkout / 'tools/yandex-backup'
        extract('services/email-auth', service)
        extract('tools/native-release', native)
        extract('tools/yandex-backup', yandex)
        staging = native / 'catalog-safe/staging'
        sys.path.insert(0, str(native))
        from release_host import Host
        host = Host.__new__(Host); host.unit = portal_unit
        for name in ('synthetic_portal_seed.py', 'synthetic_portal_wsgi.py'):
            source = staging / name
            if source.is_symlink() or not source.is_file(): raise RuntimeError('Invalid fixture composition')
            shutil.copyfile(source, service / name)
            os.chmod(service / name, 0o644)
        shutil.copyfile(native / 'catalog-safe/trigger.py', app / 'trigger.py')
        os.chmod(app / 'trigger.py', 0o644)
        mock_script = staging / 'mock_https_provider.py'
        if mock_script.is_symlink() or not mock_script.is_file(): raise RuntimeError('Invalid fake provider')

        # Generate ONLY disposable synthetic credentials; never print values.
        vault_key = os.urandom(32)
        synthetic_token = __import__('secrets').token_urlsafe(32)
        inspect_token = __import__('secrets').token_urlsafe(32)
        session_token = __import__('secrets').token_urlsafe(32)
        secrets_data = {'vault-key': vault_key, 'session-secret': os.urandom(32).hex().encode(),
                        'read-token-hash': b'0' * 64, 'fixture-marker': os.urandom(32),
                        'fixture-inspect-token': inspect_token.encode('ascii'),
                        'fixture-session': session_token.encode('ascii')}
        for name, value in secrets_data.items():
            target = tls / name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as stream: stream.write(value)
        credential_dir = Path('/etc/3dprinta-model-catalog')
        credential_dir.mkdir(mode=0o755)
        os.chmod(credential_dir, 0o755)
        (credential_dir / '.fixture-owner').write_text(suffix, encoding='ascii')
        token_path = credential_dir / 'token'
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as stream: stream.write(synthetic_token)
        (credential_dir / 'token.sha256').write_text(hashlib.sha256(synthetic_token.encode()).hexdigest(), encoding='ascii')
        os.chmod(credential_dir / 'token.sha256', 0o644)
        (tls / 'mode').write_text('ok', encoding='ascii')
        (tls / 'san.cnf').write_text('subjectAltName=DNS:api.openai.com,DNS:generativelanguage.googleapis.com\n', encoding='ascii')
        command(['/usr/bin/openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(tls / 'ca-key.pem'),
                 '-out', str(tls / 'ca.pem'), '-days', '1', '-subj', '/CN=synthetic-catalog-e2e-ca'])
        command(['/usr/bin/openssl', 'req', '-new', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(tls / 'key.pem'),
                 '-out', str(tls / 'request.pem'), '-subj', '/CN=synthetic-catalog-e2e'])
        command(['/usr/bin/openssl', 'x509', '-req', '-in', str(tls / 'request.pem'), '-CA', str(tls / 'ca.pem'),
                 '-CAkey', str(tls / 'ca-key.pem'), '-CAcreateserial', '-out', str(tls / 'cert.pem'),
                 '-days', '1', '-extfile', str(tls / 'san.cnf')])
        os.chmod(tls / 'key.pem', 0o600); os.chmod(tls / 'ca-key.pem', 0o600)
        os.chmod(tls / 'ca.pem', 0o644)
        (tls / 'hosts').write_text('127.0.0.1 localhost api.openai.com generativelanguage.googleapis.com\n', encoding='ascii')
        os.chmod(tls / 'hosts', 0o644)
        print('STAGE synthetic network', flush=True)
        command(['/usr/sbin/ip', 'netns', 'add', net]); net_created = True
        command(['/usr/sbin/ip', '-n', net, 'link', 'set', 'lo', 'up'])
        links = command(['/usr/sbin/ip', '-n', net, '-o', 'link', 'show']).decode('ascii')
        if len(links.splitlines()) != 1 or not re.search(r': lo:', links): raise RuntimeError('Unexpected network')
        if command(['/usr/sbin/ip', '-n', net, 'route', 'show']).strip(): raise RuntimeError('Unexpected route')
        mock = subprocess.Popen(['/usr/sbin/ip', 'netns', 'exec', net, '/usr/bin/python3', '-I', '-B',
                                 str(mock_script), str(tls)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'GITHUB_ACTIONS': 'true',
                                     'RUNNER_ENVIRONMENT': 'github-hosted', 'CATALOG_SYNTHETIC_STAGING': '1'})
        mock_pidfd = os.pidfd_open(mock.pid, 0)

        # Actual portal code under the exact unit/cgroup name required by its
        # current-invocation verifier. Every path/data item here is synthetic.
        unit_root = Path('/run/systemd/system')
        user = 'cfcat-' + suffix[:12]
        credentials = ''.join('LoadCredential=' + name + ':' + str(tls / name) + '\n' for name in secrets_data)
        credbase = '/run/credentials/3dprinta-portal.service/'
        portal_text = ('[Unit]\nDescription=' + descriptions[portal_unit] + '\n[Service]\nType=exec\n'
                       'DynamicUser=yes\nUser=' + user + '\nStateDirectory=3dprinta-portal\n'
                       'StateDirectoryMode=0700\nUMask=0077\nKillMode=mixed\nRestart=no\nTimeoutStopSec=30s\n'
                       'NetworkNamespacePath=/run/netns/' + net + '\nWorkingDirectory=' + str(service) + '\n'
                       'BindReadOnlyPaths=' + str(tls / 'hosts') + ':/etc/hosts\n'
                       'BindReadOnlyPaths=' + str(tls / 'ca.pem') + ':/etc/ssl/certs/ca-certificates.crt\n'
                       'Environment=GITHUB_ACTIONS=true RUNNER_ENVIRONMENT=github-hosted CATALOG_SYNTHETIC_STAGING=1\n'
                       'Environment=PORT=18731 DATABASE_PATH=/var/lib/3dprinta-portal/auth.sqlite '
                       'VAULT_PATH=/var/lib/3dprinta-portal/vault.sqlite BASE_URL=https://3dprinta.shop\n'
                       'Environment=SESSION_SECRET_FILE=' + credbase + 'session-secret VAULT_KEY_FILE=' + credbase + 'vault-key '
                       'READ_TOKEN_HASH_FILE=' + credbase + 'read-token-hash\n' + credentials +
                       'ExecStartPre=' + str(python) + ' -I -B ' + str(service / 'synthetic_portal_seed.py') + '\n'
                       'ExecStart=' + str(python) + ' -I -B -m gunicorn -c gunicorn.conf.py synthetic_portal_wsgi:application\n')
        trigger_text = ('[Unit]\nDescription=' + descriptions[trigger_unit] + '\n[Service]\nType=oneshot\n'
                        'DynamicUser=yes\nNetworkNamespacePath=/run/netns/' + net + '\n'
                        'LoadCredential=cf-catalog-token:' + str(token_path) + '\n'
                        'ExecStart=/usr/bin/python3 -I -B ' + str(app / 'trigger.py') + '\nTimeoutStartSec=40s\n')
        timer_text = ('[Unit]\nDescription=' + descriptions[timer_unit] + '\n[Timer]\n'
                      'OnCalendar=*-*-* *:*:00\nUnit=' + trigger_unit + '\n')
        for name, text in ((portal_unit, portal_text), (trigger_unit, trigger_text), (timer_unit, timer_text)):
            path = unit_root / name
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream: stream.write(text)
            written_units[name] = text
        command(['/usr/bin/systemctl', 'daemon-reload']); loaded = True
        for name, expected in written_units.items():
            def show(prop):
                return command(['/usr/bin/systemctl', 'show', name, '--property=' + prop, '--value']).decode().strip()
            if (show('Description') != descriptions[name] or
                    show('FragmentPath') != '/run/systemd/system/' + name or show('DropInPaths')):
                raise RuntimeError('Unreviewed synthetic unit configuration')
            if name in (portal_unit, trigger_unit) and show('NetworkNamespacePath') != '/run/netns/' + net:
                raise RuntimeError('Synthetic unit network namespace mismatch')
            for prop in ('PartOf', 'BoundBy', 'RequiredBy', 'ConsistsOf', 'PropagatesStopTo', 'OnSuccess', 'OnFailure'):
                if show(prop): raise RuntimeError('Unexpected synthetic unit dependency')
            if (Path('/run/systemd/system') / name).read_text(encoding='utf-8') != expected:
                raise RuntimeError('Synthetic unit changed before startup')
        print('STAGE synthetic portal startup', flush=True)
        try:
            command(['/usr/bin/systemctl', 'start', portal_unit])
        except Exception:
            # Expose only finite service-state codes. Never print journal,
            # command line, environment, credential paths or provider bodies.
            for prop in ('ActiveState', 'SubState', 'Result', 'ExecMainCode', 'ExecMainStatus'):
                try:
                    value = command(['/usr/bin/systemctl', 'show', portal_unit,
                                     '--property=' + prop, '--value']).decode('ascii').strip()
                    if re.fullmatch(r'[A-Za-z0-9_-]{1,32}', value):
                        print('SYNTHETIC_START_' + prop + '=' + value, flush=True)
                except Exception:
                    pass
            try:
                raw = command(['/usr/bin/systemctl', 'show', portal_unit,
                               '--property=ExecStartPre', '--value']).decode('ascii')
                status = re.findall(r'\bstatus=([0-9]+)', raw)
                if status: print('SYNTHETIC_START_PRE_STATUS=' + status[-1], flush=True)
            except Exception:
                pass
            raise
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                command(['/usr/sbin/ip', 'netns', 'exec', net, '/usr/bin/curl', '--silent', '--fail',
                         '--noproxy', '*', '--connect-timeout', '1', '--header', 'Host: 3dprinta.shop',
                         'http://127.0.0.1:18731/healthz'], timeout=3)
                break
            except (OSError, subprocess.SubprocessError): time.sleep(.2)
        else: raise RuntimeError('Synthetic portal unavailable')
        # Before a real provider request, verify both mock and all three portal
        # processes are actually in the intended loopback-only namespace.
        net_inode = os.stat('/run/netns/' + net).st_ino
        if net_inode == os.stat('/proc/1/ns/net').st_ino or mock.poll() is not None:
            raise RuntimeError('Synthetic network is not isolated')
        if os.stat('/proc/' + str(mock.pid) + '/ns/net').st_ino != net_inode:
            raise RuntimeError('Synthetic provider is outside the test network')
        main_pid = int(command(['/usr/bin/systemctl', 'show', portal_unit,
                                '--property=MainPID', '--value']).strip())
        # DynamicUser must be able to traverse the staged code and read only
        # the public digest; the separate root-only trigger token stays private.
        status = (Path('/proc') / str(main_pid) / 'status').read_text(encoding='ascii')
        uid_match = re.search(r'^Uid:\s+([0-9]+)', status, re.MULTILINE)
        gid_match = re.search(r'^Gid:\s+([0-9]+)', status, re.MULTILINE)
        if not uid_match or not gid_match: raise RuntimeError('Synthetic portal identity unavailable')
        identity = ['/usr/bin/setpriv', '--reuid=' + uid_match.group(1), '--regid=' + gid_match.group(1),
                    '--clear-groups', '--', '/usr/bin/test']
        for path in (service / 'synthetic_portal_wsgi.py', service / 'portal.py', app / 'trigger.py',
                     credential_dir / 'token.sha256'):
            command([*identity, '-r', str(path)], timeout=5)
        for path in (token_path, tls / 'vault-key', tls / 'ca-key.pem', tls / 'key.pem'):
            private_read = subprocess.run([*identity, '-r', str(path)], check=False,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}, timeout=5)
            if private_read.returncode != 1: raise RuntimeError('Synthetic private credential is not private')
        group = Path('/sys/fs/cgroup/system.slice') / portal_unit / 'cgroup.procs'
        pids = {int(value) for value in group.read_text(encoding='ascii').split()}
        if len(pids) != 3 or main_pid not in pids:
            raise RuntimeError('Unexpected synthetic portal process set')
        for pid in pids:
            proc = Path('/proc') / str(pid)
            if ((proc / 'cgroup').read_text(encoding='ascii').strip() != '0::/system.slice/' + portal_unit
                    or os.stat(proc / 'ns/net').st_ino != net_inode):
                raise RuntimeError('Synthetic portal process escaped fixture')
            fields = (proc / 'stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()
            if pid != main_pid and int(fields[1]) != main_pid:
                raise RuntimeError('Unexpected synthetic portal worker')
        if ({int(value) for value in group.read_text(encoding='ascii').split()} != pids
                or os.stat('/run/netns/' + net).st_ino != net_inode or mock.poll() is not None):
            raise RuntimeError('Synthetic portal process set changed')
        command(['/usr/bin/systemctl', 'start', timer_unit])
        print('STAGE synthetic timer and HTTPS', flush=True)

        # Read only synthetic diagnostic output from the fixture wrapper. The
        # token is synthetic and is supplied to curl via stdin, never argv.
        def inspect():
            args = ['/usr/sbin/ip', 'netns', 'exec', net, '/usr/bin/curl', '--silent', '--fail',
                    '--noproxy', '*', '--connect-timeout', '1', '--max-time', '3', '--header', '@-',
                    'http://127.0.0.1:18731/__fixture__/catalog']
            headers = ('Host: 3dprinta.shop\nAuthorization: Bearer ' + inspect_token + '\n').encode('ascii')
            result = subprocess.run(args, input=headers, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    check=True, timeout=5,
                                    env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}).stdout
            return json.loads(result)

        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            result = inspect()
            if ((result.get('openai', {}).get('cache') or {}).get('ids') == ['gpt-demo-alpha'] and
                    (result.get('gemini', {}).get('cache') or {}).get('ids') == ['models/gemini-demo-image', 'models/veo-demo-video']):
                break
            time.sleep(1)
        else: raise RuntimeError('Scheduled synthetic catalog refresh failed')
        page_headers = ('Host: 3dprinta.shop\nCookie: __Host-sid=' + session_token + '\n').encode('ascii')
        page_args = ['/usr/sbin/ip', 'netns', 'exec', net, '/usr/bin/curl', '--silent', '--fail',
                     '--noproxy', '*', '--connect-timeout', '1', '--max-time', '8', '--header', '@-',
                     'http://127.0.0.1:18731/settings?tab=content-factory']
        page = subprocess.run(page_args, input=page_headers, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=10,
                              env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}).stdout
        for identifier in (b'gpt-demo-alpha', b'models/gemini-demo-image', b'models/veo-demo-video'):
            if identifier not in page: raise RuntimeError('Synthetic model missing from actual page')
        for secret in (b'sk-synthetic-openai-key-only', b'synthetic-gemini-key-only',
                       synthetic_token.encode('ascii'), inspect_token.encode('ascii'), session_token.encode('ascii')):
            if secret in page: raise RuntimeError('Synthetic credential appeared on page')
        journal_log = command(['/usr/bin/journalctl', '--no-pager', '--quiet', '-u', portal_unit,
                               '-u', trigger_unit], timeout=15)
        for secret in (b'sk-synthetic-openai-key-only', b'synthetic-gemini-key-only',
                       synthetic_token.encode('ascii'), inspect_token.encode('ascii'), session_token.encode('ascii')):
            if secret in journal_log: raise RuntimeError('Synthetic credential appeared in systemd journal')
        print('PASS synthetic portal, timer, isolated HTTPS and vault refresh')

        # Direct synthetic vault-replacement smoke. This is intentionally NOT
        # a substitute for running the real restore_controller transaction.
        command(['/usr/bin/systemctl', 'stop', timer_unit], timeout=90)
        command(['/usr/bin/systemctl', 'stop', trigger_unit], timeout=90)
        trigger_host = Host.__new__(Host); trigger_host.unit = trigger_unit
        trigger_host.portal_quiescent()
        link = Path('/var/lib/3dprinta-portal')
        private = Path('/var/lib/private/3dprinta-portal')
        vault = private / 'vault.sqlite'
        marker_path = private / '.catalog-synthetic-fixture'
        if (not link.is_symlink() or os.readlink(link) != 'private/3dprinta-portal'
                or private.is_symlink() or not private.is_dir() or vault.is_symlink() or not vault.is_file()
                or marker_path.is_symlink() or not marker_path.is_file()
                or marker_path.read_text(encoding='ascii') != hashlib.sha256(secrets_data['fixture-marker']).hexdigest()):
            raise RuntimeError('Synthetic vault ownership cannot be verified')
        old_info = vault.lstat()
        if not stat.S_ISREG(old_info.st_mode) or old_info.st_nlink != 1 or old_info.st_mode & 0o077:
            raise RuntimeError('Invalid synthetic vault file')
        backup = app / 'synthetic-vault-backup.sqlite'
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600); os.close(fd)
        source_db = sqlite3.connect(vault.as_uri() + '?mode=ro', uri=True)
        backup_db = sqlite3.connect(str(backup))
        try: source_db.backup(backup_db)
        finally: backup_db.close(); source_db.close()
        old_epoch = os.readlink('/run/systemd/units/invocation:3dprinta-portal.service')
        if not re.fullmatch(r'[a-f0-9]{32}', old_epoch): raise RuntimeError('Invalid synthetic invocation')
        host.stop(); host.portal_quiescent()
        for ending in ('-wal', '-shm', '-journal'):
            if os.path.lexists(str(vault) + ending): raise RuntimeError('Synthetic SQLite sidecar remains')
        raw = backup.read_bytes()
        if not raw or len(raw) > 10 * 1024 * 1024: raise RuntimeError('Invalid synthetic backup')
        temporary = private / ('vault.synthetic-restore-' + suffix)
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchown(fd, old_info.st_uid, old_info.st_gid)
            view = memoryview(raw)
            while view:
                count = os.write(fd, view)
                if count <= 0: raise RuntimeError('Synthetic backup write failed')
                view = view[count:]
            os.fsync(fd)
        finally: os.close(fd)
        # The fixture owns this newly created vault and unit; both have been
        # checked and the complete portal cgroup is stopped before replacement.
        os.replace(temporary, vault)
        fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try: os.fsync(fd)
        finally: os.close(fd)
        command(['/usr/bin/systemctl', 'start', portal_unit])
        new_epoch = os.readlink('/run/systemd/units/invocation:3dprinta-portal.service')
        if not re.fullmatch(r'[a-f0-9]{32}', new_epoch) or new_epoch == old_epoch:
            raise RuntimeError('Synthetic portal invocation did not change')
        deadline = time.monotonic() + 40
        while True:
            try:
                restored = inspect()
                break
            except (OSError, subprocess.SubprocessError, ValueError):
                if time.monotonic() >= deadline: raise RuntimeError('Restored synthetic portal unavailable') from None
                time.sleep(.2)
        if (restored.get('openai', {}).get('cache') is not None or
                restored.get('gemini', {}).get('cache') is not None):
            raise RuntimeError('Old synthetic cache survived a new invocation')
        for key in (b'sk-synthetic-openai-key-only', b'synthetic-gemini-key-only', synthetic_token.encode('ascii')):
            if key in vault.read_bytes(): raise RuntimeError('Synthetic credential appeared in vault plaintext')
        print('PASS direct synthetic vault replacement invalidated old cache after restart')

        # Exercise the actual restore-controller recovery function with a
        # synthetic Transaction/Host facade. The real Host.stop, cgroup guard,
        # snapshot validation and restore_files.rollback are not stubbed.
        # Admission barrier, gate lock and durable journal here are synthetic;
        # this is not a test of their production implementations.
        print('STAGE synthetic controller recovery', flush=True)
        sys.path.insert(0, str(yandex))
        import restore_controller
        import restore_files
        from release_host import atomic_json
        state_dir = Path('/var/lib') / ('cf-catalog-e2e-state-' + suffix)
        if os.path.lexists(state_dir): raise RuntimeError('Synthetic controller state exists')
        state_dir.mkdir(mode=0o700)
        (state_dir / '.fixture-owner').write_text(suffix, encoding='ascii')
        txn_id = uuid.uuid4().hex[:16]
        before_dir = state_dir / 'backups' / txn_id / 'before'
        before_dir.mkdir(mode=0o700, parents=True)
        os.chmod(before_dir.parent.parent, 0o700)
        os.chmod(before_dir.parent, 0o700)
        host.stop(); host.portal_quiescent()
        current_info = vault.lstat()
        records = restore_files.snapshot(private, before_dir, uid=current_info.st_uid)
        # Positive precondition: prove the actual offline snapshot contains
        # the previous encrypted provider caches before testing invalidation.
        # Otherwise a missing cache would make the post-restore check vacuous.
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        vault_record = records.get('vault.sqlite')
        if not isinstance(vault_record, dict): raise RuntimeError('Synthetic vault snapshot unavailable')
        snapshot_path = before_dir / vault_record['file']
        with sqlite3.connect(snapshot_path.as_uri() + '?mode=ro', uri=True) as db:
            for provider, expected_ids in (('openai', ['gpt-demo-alpha']),
                                           ('gemini', ['models/gemini-demo-image', 'models/veo-demo-video'])):
                slot = 'content_factory_catalog_atomic_' + provider
                row = db.execute('SELECT blob FROM vault WHERE provider=?', (slot,)).fetchone()
                if row is None: raise RuntimeError('Synthetic snapshot lacks old cache')
                blob = bytes(row[0])
                state = json.loads(AESGCM(vault_key).decrypt(blob[:12], blob[12:], slot.encode('ascii')))
                if (not isinstance(state, dict) or not isinstance(state.get('cache'), dict)
                        or state['cache'].get('ids') != expected_ids):
                    raise RuntimeError('Synthetic snapshot cache precondition failed')
        atomic_json(before_dir.parent / 'cd-snapshot.json', {'txn': txn_id})
        with sqlite3.connect(str(vault)) as db:
            db.execute('INSERT OR REPLACE INTO vault(provider,blob) VALUES(?,?)',
                       ('cf_synthetic_after_snapshot', b'fixture-only'))
            # Fixture-only accounting adjustment: let one OpenAI request start
            # immediately and suppress the Gemini request during this phase.
            # Production quota/cooldown behavior is tested independently.
            now = int(time.time())
            for provider in ('openai', 'gemini'):
                slot = 'content_factory_catalog_atomic_' + provider
                row = db.execute('SELECT blob FROM vault WHERE provider=?', (slot,)).fetchone()
                if row is None: raise RuntimeError('Synthetic accounting unavailable')
                blob = bytes(row[0])
                state = json.loads(AESGCM(vault_key).decrypt(blob[:12], blob[12:], slot.encode('ascii')))
                last = now - 7200 if provider == 'openai' else now
                state.update(lease=None, attempt_count=1, last_started=last,
                             last_attempt={'attempted_at': last, 'outcome': 'unavailable'})
                nonce = os.urandom(12)
                encrypted = nonce + AESGCM(vault_key).encrypt(
                    nonce, json.dumps(state, separators=(',', ':')).encode(), slot.encode('ascii'))
                db.execute('UPDATE vault SET blob=? WHERE provider=?', (encrypted, slot))
        with sqlite3.connect(vault.as_uri() + '?mode=ro', uri=True) as db:
            marker_row = db.execute('SELECT blob FROM vault WHERE provider=?', ('cf_synthetic_after_snapshot',)).fetchone()
            if marker_row is None or bytes(marker_row[0]) != b'fixture-only':
                raise RuntimeError('Synthetic post-snapshot marker not written')
        command(['/usr/bin/systemctl', 'start', portal_unit])
        deadline = time.monotonic() + 40
        while True:
            try: inspect(); break
            except (OSError, subprocess.SubprocessError, ValueError):
                if time.monotonic() >= deadline: raise RuntimeError('Synthetic recovery portal unavailable') from None
                time.sleep(.2)
        before_recovery_epoch = os.readlink('/run/systemd/units/invocation:3dprinta-portal.service')
        stopped_before_rollback = [False]
        rollback_called = [False]
        completed = [False]
        helper_poller = [None]
        trigger_request = [None]
        in_flight_observed = [False]
        helper_exited_before_stop = [False]

        class FixtureGuard:
            def verify(self, *_args): pass

        class FixtureHost:
            state = state_dir
            # Emulate the installed predecessor, which has no
            # portal_quiescent method; recovery must use its compatibility
            # barrier against this real synthetic systemd unit.
            unit = portal_unit
            cfg = {'databases': ['/var/lib/3dprinta-portal/auth.sqlite',
                                 '/var/lib/3dprinta-portal/vault.sqlite']}
            def current(self): return 'synthetic-release'
            def verify(self, name, sha):
                if name != 'synthetic-release' or sha != 'synthetic-sha': raise RuntimeError('Synthetic release changed')
            def check_unit(self):
                path = Path('/run/systemd/system') / portal_unit
                if path.is_symlink() or path.read_text(encoding='utf-8') != written_units[portal_unit]:
                    raise RuntimeError('Synthetic portal unit changed')
            def settled(self): host.settled()
            def reserve(self, _enabled): pass  # no production socket is involved
            def barrier(self, _txn, _mark, _enabled): pass  # isolated namespace, not real nft barrier
            def props(self): return host.props()
            def process(self, _name):
                props = host.props()
                pid = int(props['MainPID'])
                group = '/system.slice/' + portal_unit
                if props['ActiveState'] != 'active' or props['ControlGroup'] != group or pid <= 1:
                    raise RuntimeError('Synthetic portal process unavailable')
                return pid, props['InvocationID'], group
            def stop(self):
                host.stop(); host.portal_quiescent(); stopped_before_rollback[0] = True
            def catalogue_quiescent(self): host.portal_quiescent()

        class FixtureTxn:
            def __init__(self):
                self.host = FixtureHost()
                self.pending = state_dir / 'pending.json'
                self.market_hold = state_dir / 'synthetic-hold'
            def phase(self, journal, phase):
                journal['phase'] = phase
                atomic_json(self.pending, journal)
            def gate_lock(self, **_kwargs): return contextlib.nullcontext(FixtureGuard())
            def drain(self, name, _mark, **_kwargs):
                pid, epoch, group = self.host.process(name)
                poller = helper_poller[0]
                if poller is None or poller.poll(0) or trigger_request[0] is None:
                    raise RuntimeError('Synthetic helper was not in flight at recovery start')
                in_flight_observed[0] = True
                deadline = time.monotonic() + 22
                while time.monotonic() < deadline:
                    if (poller.poll(0) and trigger_request[0].poll() is not None
                            and host.workers_idle(pid, group)):
                        if trigger_request[0].returncode == 0:
                            raise RuntimeError('Hanging synthetic provider reported success')
                        if self.host.process(name) != (pid, epoch, group):
                            raise RuntimeError('Synthetic portal changed during drain')
                        helper_exited_before_stop[0] = True
                        return pid, epoch, group
                    time.sleep(.1)
                raise RuntimeError('Synthetic in-flight helper failed to drain')
            def start(self, _journal, _name, _guard):
                command(['/usr/bin/systemctl', 'start', portal_unit])
            def complete(self, _journal, _name, _sha):
                completed[0] = True
                self.pending.unlink()

        txn = FixtureTxn()
        journal = {'txn': txn_id, 'mark': 1, 'old': 'synthetic-release', 'new': 'synthetic-release',
                   'old_sha': 'synthetic-sha', 'new_sha': 'synthetic-sha', 'restore': 1,
                   'restore_state': 'modifying', 'phase': 'restoring', 'records': records}
        atomic_json(txn.pending, journal)
        # Start an actual portal helper against a deliberately stalled local
        # synthetic HTTPS provider immediately before controller recovery.
        # The fixture Txn.drain waits for the real helper/HTTP request to finish;
        # production nft/gate admission remains intentionally stubbed.
        (tls / 'mode').write_text('hang', encoding='ascii')
        hang_started = tls / 'hang-start'
        if hang_started.exists(): raise RuntimeError('Unexpected prior synthetic hang')
        trigger_started = time.monotonic()
        trigger_request[0] = subprocess.Popen(['/usr/bin/systemctl', 'start', trigger_unit],
                                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                              stderr=subprocess.DEVNULL, close_fds=True,
                                              env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        while not hang_started.is_file():
            if trigger_request[0].poll() is not None or time.monotonic() - trigger_started >= 7:
                raise RuntimeError('Synthetic hanging provider did not start')
            time.sleep(.05)
        pids = {int(value) for value in group.read_text(encoding='ascii').split()}
        helpers = []
        for pid in pids:
            proc = Path('/proc') / str(pid)
            args = (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
            if len(args) == 5 and args[3] == os.fsencode(service / 'content_factory_catalog_helper.py'):
                fields = (proc / 'stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()
                parent = int(fields[1])
                if (parent not in pids or args[4] != str(parent).encode('ascii')
                        or (proc / 'cgroup').read_text(encoding='ascii').strip() != '0::/system.slice/' + portal_unit
                        or os.stat(proc / 'ns/net').st_ino != net_inode):
                    raise RuntimeError('Synthetic helper identity mismatch')
                helpers.append(pid)
        if len(helpers) != 1 or time.monotonic() - trigger_started >= 8:
            raise RuntimeError('Synthetic in-flight helper unavailable')
        helper_fd = os.pidfd_open(helpers[0], 0)
        poller = select.poll(); poller.register(helper_fd, select.POLLIN)
        if poller.poll(0):
            os.close(helper_fd)
            raise RuntimeError('Synthetic helper already exited')
        helper_poller[0] = poller
        real_rollback = restore_files.rollback
        def checked_rollback(*args, **kwargs):
            if (not in_flight_observed[0] or not helper_exited_before_stop[0]
                    or not poller.poll(0) or not stopped_before_rollback[0]):
                raise RuntimeError('Rollback started before helper drained and portal stopped')
            host.portal_quiescent()
            rollback_called[0] = True
            return real_rollback(*args, **kwargs)
        try:
            with patch.object(restore_files, 'rollback', side_effect=checked_rollback):
                restore_controller.recover(txn, journal)
        finally:
            os.close(helper_fd)
            if trigger_request[0] is not None and trigger_request[0].poll() is None:
                try: trigger_request[0].wait(timeout=30)
                except subprocess.TimeoutExpired: raise RuntimeError('Synthetic trigger did not finish') from None
        if not rollback_called[0] or not completed[0] or txn.pending.exists():
            raise RuntimeError('Synthetic controller recovery incomplete')
        after_recovery_epoch = os.readlink('/run/systemd/units/invocation:3dprinta-portal.service')
        if after_recovery_epoch == before_recovery_epoch or not re.fullmatch(r'[a-f0-9]{32}', after_recovery_epoch):
            raise RuntimeError('Synthetic controller recovery reused an invocation')
        with sqlite3.connect(vault.as_uri() + '?mode=ro', uri=True) as db:
            if db.execute('SELECT 1 FROM vault WHERE provider=?', ('cf_synthetic_after_snapshot',)).fetchone():
                raise RuntimeError('Synthetic controller did not restore prior vault')
        deadline = time.monotonic() + 40
        while True:
            try: recovered = inspect(); break
            except (OSError, subprocess.SubprocessError, ValueError):
                if time.monotonic() >= deadline: raise RuntimeError('Synthetic portal recovery unavailable') from None
                time.sleep(.2)
        if (recovered.get('openai', {}).get('cache') is not None or
                recovered.get('gemini', {}).get('cache') is not None):
            raise RuntimeError('Synthetic controller recovery revived an old cache')
        print('PASS real restore-controller recovery drained an in-flight synthetic helper before stop and rollback')

        # Exercise real helper/portal failure paths against a mock that echoes
        # ONLY synthetic keys. Reset synthetic encrypted accounting offline to
        # avoid waiting an hour between cases; this is not a quota test.
        synthetic_secrets = (b'sk-synthetic-openai-key-only', b'synthetic-gemini-key-only',
                             synthetic_token.encode('ascii'), inspect_token.encode('ascii'), session_token.encode('ascii'))
        deadline = time.monotonic() + 8
        while not (tls / 'hang-finished').is_file():
            if time.monotonic() >= deadline: raise RuntimeError('Synthetic mock did not finish stalled request')
            time.sleep(.1)
        for mode, expected_status in (('echo-401', '401'), ('echo-error', '429')):
            print('STAGE synthetic provider error ' + expected_status, flush=True)
            host.stop(); host.portal_quiescent()
            info = vault.lstat()
            if (vault.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_mode & 0o077 or marker_path.is_symlink()
                    or marker_path.read_text(encoding='ascii') != hashlib.sha256(secrets_data['fixture-marker']).hexdigest()):
                raise RuntimeError('Synthetic vault changed before error test')
            now = int(time.time())
            day = datetime.now(ZoneInfo('Europe/Moscow')).date().isoformat()
            with sqlite3.connect(str(vault)) as db:
                db.execute('BEGIN IMMEDIATE')
                for provider in ('openai', 'gemini'):
                    slot = 'content_factory_catalog_atomic_' + provider
                    row = db.execute('SELECT blob FROM vault WHERE provider=?', (slot,)).fetchone()
                    if row is None: raise RuntimeError('Synthetic accounting unavailable')
                    blob = bytes(row[0])
                    state = json.loads(AESGCM(vault_key).decrypt(blob[:12], blob[12:], slot.encode('ascii')))
                    state.update(day=day, lease=None, attempt_count=0, last_started=now - 7200,
                                 last_attempt={'attempted_at': now - 7200, 'outcome': 'unavailable'})
                    nonce = os.urandom(12)
                    encrypted = nonce + AESGCM(vault_key).encrypt(
                        nonce, json.dumps(state, separators=(',', ':')).encode(), slot.encode('ascii'))
                    db.execute('UPDATE vault SET blob=? WHERE provider=?', (encrypted, slot))
            (tls / 'mode').write_text(mode, encoding='ascii')
            events = tls / 'events'
            if events.exists(): events.unlink()
            command(['/usr/bin/systemctl', 'start', portal_unit])
            deadline = time.monotonic() + 40
            while True:
                try: inspect(); break
                except (OSError, subprocess.SubprocessError, ValueError):
                    if time.monotonic() >= deadline: raise RuntimeError('Synthetic error portal unavailable') from None
                    time.sleep(.2)
            if (mock.poll() is not None or os.stat('/run/netns/' + net).st_ino != net_inode
                    or os.stat('/proc/' + str(mock.pid) + '/ns/net').st_ino != net_inode):
                raise RuntimeError('Synthetic provider namespace changed')
            portal_pid = int(command(['/usr/bin/systemctl', 'show', portal_unit,
                                      '--property=MainPID', '--value']).strip())
            if os.stat('/proc/' + str(portal_pid) + '/ns/net').st_ino != net_inode:
                raise RuntimeError('Synthetic portal namespace changed')
            # The trigger must report failure. The separately checked mock
            # event labels and sanitized attempt state prove which provider
            # failures ran; this result alone does not reveal HTTP status.
            result = subprocess.run(['/usr/bin/systemctl', 'start', trigger_unit], check=False,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=45, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
            if result.returncode == 0: raise RuntimeError('Synthetic provider error reported success')
            observed_events = events.read_text(encoding='ascii').splitlines() if events.is_file() else []
            if observed_events != ['openai:' + expected_status, 'gemini:' + expected_status]:
                raise RuntimeError('Synthetic provider error cases were not exercised')
            failed = inspect()
            for provider in ('openai', 'gemini'):
                attempt = failed.get(provider, {}).get('attempt')
                if not isinstance(attempt, dict) or attempt.get('outcome') != 'unavailable':
                    raise RuntimeError('Synthetic provider failure status unavailable')
            page = subprocess.run(page_args, input=page_headers, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  check=True, timeout=10, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}).stdout
            journal_log = command(['/usr/bin/journalctl', '--no-pager', '--quiet', '-u', portal_unit,
                                   '-u', trigger_unit], timeout=15)
            raw_vault = vault.read_bytes()
            for secret in synthetic_secrets:
                if secret in page or secret in journal_log or secret in raw_vault:
                    raise RuntimeError('Synthetic credential appeared in observable output')
            with sqlite3.connect(vault.as_uri() + '?mode=ro', uri=True) as db:
                for provider in ('openai', 'gemini'):
                    slot = 'content_factory_catalog_atomic_' + provider
                    row = db.execute('SELECT blob FROM vault WHERE provider=?', (slot,)).fetchone()
                    if row is None: raise RuntimeError('Synthetic error accounting missing')
                    blob = bytes(row[0])
                    clear = AESGCM(vault_key).decrypt(blob[:12], blob[12:], slot.encode('ascii'))
                    if any(secret in clear for secret in synthetic_secrets):
                        raise RuntimeError('Synthetic credential appeared in catalog state')
            print('PASS synthetic provider error ' + expected_status + ' redacted in page, journal and vault')
    finally:
        # Fail closed on unknown ownership/state. StateDirectory and /etc
        # fixtures are intentionally left for disposal of the ephemeral VM.
        try:
            if loaded:
                for unit, label in ((timer_unit, 'timer'), (trigger_unit, 'trigger'), (portal_unit, 'portal')):
                    print('STAGE synthetic cleanup stop ' + label, flush=True)
                    observed = command(['/usr/bin/systemctl', 'show', unit, '--property=Description', '--value']).decode().strip()
                    if observed != descriptions[unit]: raise RuntimeError('Fixture unit identity changed')
                    command(['/usr/bin/systemctl', 'stop', unit], timeout=90)
                print('STAGE synthetic cleanup portal quiescence', flush=True)
                host.portal_quiescent()
                trigger_host = Host.__new__(Host); trigger_host.unit = trigger_unit
                trigger_host.settled()
                trigger_state = trigger_host.props()
                if trigger_state.get('ActiveState') == 'failed':
                    # This fixture intentionally runs failing oneshots. Reset
                    # their failed state only after explicit stop, no jobs and
                    # zero MainPID; the normal cgroup-empty check still follows.
                    if (trigger_state.get('MainPID') != '0' or
                            trigger_state.get('ControlGroup') not in ('', '/system.slice/' + trigger_unit)):
                        raise RuntimeError('Synthetic failed trigger is still running')
                    command(['/usr/bin/systemctl', 'reset-failed', trigger_unit])
                print('STAGE synthetic cleanup trigger quiescence', flush=True)
                trigger_host.portal_quiescent()
                timer_host = Host.__new__(Host); timer_host.unit = timer_unit
                timer_host.settled()
                if command(['/usr/bin/systemctl', 'show', timer_unit,
                            '--property=ActiveState', '--value']).strip() != b'inactive':
                    raise RuntimeError('Synthetic timer did not stop')
                for name, expected in written_units.items():
                    path = Path('/run/systemd/system') / name
                    info = path.lstat()
                    if (path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                            or info.st_nlink != 1 or path.read_text(encoding='utf-8') != expected):
                        raise RuntimeError('Fixture unit file changed')
                    path.unlink()
                command(['/usr/bin/systemctl', 'daemon-reload'])
                safe_to_remove_units = True
                print('PASS synthetic unit cleanup', flush=True)
        finally:
            if mock is not None and mock_pidfd is not None:
                try:
                    if mock.poll() is None:
                        # pidfd prevents a recycled PID from selecting another process.
                        signal.pidfd_send_signal(mock_pidfd, signal.SIGTERM)
                        try: mock.wait(timeout=5)
                        except subprocess.TimeoutExpired: raise RuntimeError('Synthetic mock still running') from None
                finally:
                    os.close(mock_pidfd)
            if net_created and safe_to_remove_units and (mock is None or mock.poll() is not None):
                if command(['/usr/sbin/ip', 'netns', 'pids', net]).strip():
                    raise RuntimeError('Synthetic network still has processes')
                command(['/usr/sbin/ip', 'netns', 'delete', net])
                print('PASS synthetic network cleanup', flush=True)
        # Deliberately do not recursively delete app, TLS, credentials or state:
        # their runner is disposable and an incomplete cleanup is safer.


if __name__ == '__main__':
    try: main()
    except Exception:
        # Error details may contain synthetic credentials or response bodies.
        raise SystemExit(1) from None
