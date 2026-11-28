"""Disposable systemd experiment with the predecessor restore-broker imports.

Stopping a synthetic socket is not a complete production admission barrier.
This test does not call the real broker, perform a restore, or access secrets.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

SOURCE = Path('/var/lib/cf-broker-drain-source')
BROKER = r'''import fcntl, os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'installed'))
import restore_broker
import cd, restore_controller
new_restore = hasattr(restore_controller, '_portal_quiescent')
new_cd = '936b9dbf08faf800f787d35217b67368c16a0fd74ac0eefb3268752c6d3954fe' in cd.MARKET_REPORT_SUCCESSORS
pid = str(os.getpid())
(root / 'state' / ('entered-' + pid)).write_text(str(int(new_restore)) + str(int(new_cd)))
deadline = time.monotonic() + 35
while not (root / 'state' / ('release-' + pid)).exists():
    if time.monotonic() > deadline: raise SystemExit(1)
    time.sleep(.05)
with (root / 'state' / 'deploy.lock').open('rb') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    (root / 'state' / ('done-' + pid)).write_text(str(int(new_restore)) + str(int(new_cd)))
'''


def command(args, *, check=True):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=check, timeout=20, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})


def await_one(directory, prefix, *, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        paths = list(directory.glob(prefix + '*'))
        if len(paths) == 1:
            return paths[0]
        if len(paths) > 1: raise RuntimeError('Unexpected duplicate synthetic event')
        time.sleep(.05)
    raise RuntimeError('Synthetic event timed out')


def unit_active(prefix):
    result = command(['/usr/bin/systemctl', 'list-units', prefix + '@*.service', '--all',
                      '--state=active,activating', '--no-legend', '--no-pager', '--plain'])
    return bool(result.stdout.strip())


def await_drained(prefix):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        jobs = command(['/usr/bin/systemctl', 'list-jobs', '--no-legend', '--no-pager']).stdout.decode()
        if not unit_active(prefix) and prefix not in jobs: return
        time.sleep(.05)
    raise RuntimeError('Synthetic broker did not drain')


def connect(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))


def main():
    if (sys.platform != 'linux' or os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true' or
            os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
            os.environ.get('CF_BROKER_DRAIN_SYNTHETIC') != '1'):
        raise ValueError('Disposable GitHub-hosted runner required')
    st = SOURCE.lstat()
    if SOURCE.is_symlink() or not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
        raise ValueError('Untrusted synthetic source')
    spec = importlib.util.spec_from_file_location('fixture_pair', SOURCE / 'actual_pair_fixture.py')
    if spec is None or spec.loader is None: raise RuntimeError('Synthetic pair unavailable')
    pair = importlib.util.module_from_spec(spec); spec.loader.exec_module(pair)
    os.environ['CF_ACTUAL_PAIR_SYNTHETIC'] = '1'
    root = Path(tempfile.mkdtemp(prefix='cf-actual-pair-', dir='/tmp'))
    os.chmod(root, 0o700)
    sys.path.insert(0, str(SOURCE))
    import controller_upgrade
    prefix = 'wbozon-restore'
    for unit in (prefix + '.socket', prefix + '@catalogprobe.service'):
        if command(['/usr/bin/systemctl', 'show', unit, '-p', 'LoadState', '--value'], check=False).stdout.strip() != b'not-found':
            raise RuntimeError('Disposable VM already has a restore unit')
    sockunit, service = prefix + '.socket', prefix + '@.service'
    sockpath = Path('/run') / (prefix + '.sock')
    unitpaths = []
    try:
        for name in ('state', 'installed', 'old', 'new'): (root / name).mkdir(mode=0o700)
        for name, data in (('.synthetic-root', pair.MARKER), ('closed', b'closed\n'),
                           ('state/deploy.lock', b'')):
            (root / name).write_bytes(data); (root / name).chmod(0o600)
        for path in SOURCE.glob('old-dep-*.py'):
            target = root / 'installed' / path.name.removeprefix('old-dep-')
            target.write_bytes(path.read_bytes()); target.chmod(0o600)
        for name in pair.NAMES:
            old = (SOURCE / ('old-' + name)).read_bytes().replace(b'\n', b'\r\n')
            new = (SOURCE / ('new-' + name)).read_bytes()
            for directory, data in (('installed', old), ('old', old), ('new', new)):
                target = root / directory / name
                target.write_bytes(data); target.chmod(0o644 if directory == 'installed' else 0o600)
        script = root / 'synthetic_broker.py'; script.write_text(BROKER); script.chmod(0o600)
        units = {
            sockunit: '[Socket]\nListenStream=' + str(sockpath) + '\nAccept=yes\nSocketMode=0600\n',
            service: '[Service]\nSlice=system.slice\nType=oneshot\nStandardInput=socket\nExecStart=/usr/bin/python3 -I -B ' +
                     str(script) + ' ' + str(root) + '\n',
        }
        for name, data in units.items():
            path = Path('/run/systemd/system') / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            unitpaths.append(path)
            with os.fdopen(fd, 'w') as stream: stream.write(data)
        command(['/usr/bin/systemctl', 'daemon-reload'])
        command(['/usr/bin/systemctl', 'start', sockunit])
        connect(sockpath)
        event = await_one(root / 'state', 'entered-')
        if event.read_text() != '00': raise RuntimeError('Predecessor import differs')
        pid = event.name.removeprefix('entered-')
        def drain():
            if pid not in controller_upgrade.broker_processes(Path('/proc')):
                raise RuntimeError('Existing restore process must be identified')
            (root / 'state' / 'draining').touch()
            controller_upgrade.drain_brokers()
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(controller_upgrade.transition, root / 'installed', root / 'new',
                                   validate=lambda: None, drain=drain)
            try:
                await_one(root / 'state', 'draining')
                if (root / 'installed/cd.py').read_bytes() != (root / 'old/cd.py').read_bytes():
                    raise RuntimeError('Release was admitted while old restore was running')
            finally:
                (root / 'state' / ('release-' + pid)).touch(mode=0o600)
            task.result(timeout=20)
        done = await_one(root / 'state', 'done-')
        if done.read_text() != '00': raise RuntimeError('Old process unexpectedly changed generation')
        await_drained(prefix)
        event.unlink(); done.unlink(); (root / 'state' / ('release-' + pid)).unlink()
        connect(sockpath)
        event = await_one(root / 'state', 'entered-')
        if event.read_text() != '11': raise RuntimeError('Successor import differs')
        pid = event.name.removeprefix('entered-')
        (root / 'state' / ('release-' + pid)).touch(mode=0o600)
        done = await_one(root / 'state', 'done-')
        if done.read_text() != '11': raise RuntimeError('Successor process unexpectedly changed generation')
        await_drained(prefix)
        print('PASS live socket and in-flight restore during controller upgrade on disposable systemd')
    finally:
        command(['/usr/bin/systemctl', 'stop', sockunit], check=False)
        command(['/usr/bin/systemctl', 'stop', prefix + '@*.service'], check=False)
        for path in unitpaths:
            path.unlink(missing_ok=True)
        command(['/usr/bin/systemctl', 'daemon-reload'], check=False)
        shutil.rmtree(root)


if __name__ == '__main__': main()
