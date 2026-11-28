"""Synthetic systemd admission experiment, ONLY on disposable GH-hosted VM.

No production controller, paths, data, credentials or service may be used.
It models one already-trusted entry wrapper; it does not install one on a host.
This is not proof of real admission closure, reboot recovery or safe bootstrap.
"""
import fcntl
import hashlib
import importlib.util
import os
import re
import socket
import stat
import subprocess
import sys
import time
import tempfile
import uuid
from pathlib import Path

ENTRY = r'''import fcntl, os, sys, time
root, role = sys.argv[1:]
if role == 'condition-start':
    with open(root + '/events', 'a', encoding='ascii') as f: f.write('condition-start:executed\n')
    raise SystemExit(0)
fd = os.open(root + '/gate', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
try:
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
except BlockingIOError:
    with open(root + '/events', 'a', encoding='ascii') as f: f.write(role + ':denied\n')
    raise SystemExit(1)
try:
    closed = os.path.lexists(root + '/closed')
    if not closed and os.path.exists(root + '/transition-path'):
        with open(root + '/transition-path', encoding='ascii') as f: target = f.read().strip()
        values = []
        for index, name in enumerate(('controller-a.py', 'controller-b.py', 'controller-c.py')):
            with open(target + '/installed/' + name, 'rb') as f: values.append(f.read())
        old = [('fixture-old-' + str(index) + '\n').encode() for index in range(3)]
        new = [('fixture-new-' + str(index) + '\n').encode() for index in range(3)]
        if values not in (old, new):
            with open(root + '/events', 'a', encoding='ascii') as f: f.write(role + ':mixed\n')
            raise SystemExit(1)
    with open(root + '/events', 'a', encoding='ascii') as f:
        f.write(role + (':denied\n' if closed else ':allowed\n'))
    if closed: raise SystemExit(1)
    if role == 'hold':
        until = time.monotonic() + 20
        while not os.path.lexists(root + '/release'):
            if time.monotonic() >= until: raise SystemExit(1)
            time.sleep(.05)
finally:
    os.close(fd)
'''


def command(args, timeout=20):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, check=True, timeout=timeout,
                          env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})


def output(args, timeout=20):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=True, timeout=timeout,
                          env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}).stdout.decode('ascii')


def main():
    if (sys.platform != 'linux' or os.geteuid() != 0 or
            os.environ.get('GITHUB_ACTIONS') != 'true' or
            os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
            os.environ.get('CATALOG_ADMISSION_SYNTHETIC') != '1'):
        raise ValueError('Disposable GitHub-hosted VM required')
    for path in (Path('/'), Path('/var'), Path('/var/lib'), Path('/run'), Path('/run/systemd'),
                 Path('/run/systemd/system')):
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode) or path.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError('Untrusted fixture parent')
    suffix = uuid.uuid4().hex
    root = Path('/var/lib') / ('cf-admission-test-' + suffix)
    root.mkdir(mode=0o700)
    prefix = 'cf-admission-' + suffix[:16]
    deploy, recover, condition = (prefix + '-' + item + '.service' for item in ('deploy', 'recover', 'condition'))
    sockunit, socketservice, holder = prefix + '.socket', prefix + '@.service', prefix + '-hold.service'
    sockpath = '/run/' + prefix + '.sock'
    entry = root / 'entry.py'
    entry.write_text(ENTRY, encoding='ascii'); entry.chmod(0o600)
    (root / 'gate').write_bytes(b''); (root / 'gate').chmod(0o600)
    (root / 'events').write_bytes(b''); (root / 'events').chmod(0o600)
    run = '/usr/bin/python3 -I -B ' + str(entry) + ' ' + str(root) + ' '
    unlimited = '[Unit]\nStartLimitIntervalSec=0\n'
    units = {
        deploy: unlimited + '[Service]\nType=oneshot\nExecStart=' + run + 'deploy\n',
        recover: unlimited + '[Service]\nType=oneshot\nExecStart=' + run + 'recover\n',
        condition: unlimited + '[Service]\nType=oneshot\nExecCondition=' + run + 'condition\nExecStart=' + run + 'condition-start\n',
        sockunit: unlimited + '[Socket]\nListenStream=' + sockpath + '\nAccept=yes\nSocketMode=0600\n',
        socketservice: unlimited + '[Service]\nType=oneshot\nSlice=system.slice\nStandardInput=socket\nExecStart=' + run + 'restore\n',
        holder: unlimited + '[Service]\nType=oneshot\nExecStart=' + run + 'hold\n',
    }
    paths = {}
    loaded = False
    gate = None
    holder_proc = None
    try:
        print('STAGE synthetic unit setup', flush=True)
        for name, content in units.items():
            path = Path('/run/systemd/system') / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            paths[path] = content
            with os.fdopen(fd, 'w', encoding='ascii') as out: out.write(content)
        command(['/usr/bin/systemctl', 'daemon-reload']); loaded = True
        command(['/usr/bin/systemctl', 'start', sockunit])

        def events(): return (root / 'events').read_text(encoding='ascii').splitlines()
        def await_events(expected):
            until = time.monotonic() + 15
            while time.monotonic() < until:
                observed = events()
                if all(observed.count(item) >= count for item, count in expected.items()): return
                time.sleep(.05)
            print('STAGE synthetic admission event timeout', flush=True)
            for label in sorted(expected):
                print('EVENT', label, observed.count(label), expected[label], flush=True)
            raise RuntimeError('synthetic admission events unavailable')
        def exercise(outcome, counts):
            processes = [subprocess.Popen(['/usr/bin/systemctl', 'start', name], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                         env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
                         for name in (deploy, recover, condition)]
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(4); connection.connect(sockpath)
                    # Closing is sufficient to cause socket activation.
                statuses = [proc.wait(timeout=15) for proc in processes]
                if outcome == 'allowed' and any(status != 0 for status in statuses):
                    raise RuntimeError('synthetic allowed entry failed')
                if outcome == 'denied' and (statuses[0] == 0 or statuses[1] == 0):
                    raise RuntimeError('synthetic closed entry succeeded')
                for role in ('deploy', 'recover', 'condition', 'restore'):
                    counts[role + ':' + outcome] = counts.get(role + ':' + outcome, 0) + 1
                await_events(counts)
                observed = events()
                for role in ('deploy', 'recover', 'condition', 'restore'):
                    for state in ('allowed', 'denied'):
                        label = role + ':' + state
                        if observed.count(label) != counts.get(label, 0):
                            raise RuntimeError('unexpected synthetic admission event')
                if observed.count('condition-start:executed') != counts.get('condition:allowed', 0):
                    raise RuntimeError('ExecStart ran without an allowed condition')
                if any(line.endswith(':mixed') for line in observed):
                    raise RuntimeError('synthetic mixed generation admitted')
            finally:
                for proc in processes:
                    if proc.poll() is None: proc.kill(); proc.wait(timeout=5)

        counts = {}
        print('STAGE synthetic baseline', flush=True)
        exercise('allowed', counts)
        holder_proc = subprocess.Popen(['/usr/bin/systemctl', 'start', holder], stdin=subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                      env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        await_events({'hold:allowed': 1})
        gate = os.open(root / 'gate', os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        info = os.fstat(gate)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
            raise ValueError('invalid synthetic gate')
        fd = os.open(root / 'closed', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.fsync(fd); os.close(fd)
        dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        os.fsync(dfd); os.close(dfd)
        print('STAGE synthetic closed with in-flight entry', flush=True)
        exercise('denied', counts)
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise RuntimeError('exclusive gate failed to wait for admitted entry')
        (root / 'release').write_bytes(b'')
        if holder_proc.wait(timeout=15) != 0: raise RuntimeError('synthetic holder failed')
        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print('STAGE synthetic exclusive closure', flush=True)
        exercise('denied', counts)
        if os.environ.get('CATALOG_BOOTSTRAP_INTEGRATION') == '1':
            # Fixed root-owned input must be prepared from the exact reviewed
            # commit by the disposable-VM bootstrap; never import checkout code.
            source_dir = Path('/var/lib/cf-admission-bootstrap-source')
            source = source_dir / 'controller_bootstrap_fixture.py'
            directory = source_dir.lstat(); st = source.lstat()
            if (source_dir.is_symlink() or not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or
                    stat.S_IMODE(directory.st_mode) != 0o700 or source.is_symlink() or
                    not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or
                    stat.S_IMODE(st.st_mode) != 0o600 or
                    hashlib.sha256(source.read_bytes()).hexdigest() !=
                    'ac86e4b361308e53031c192f78da8c6d03c9e1eee84912cd41b1bf13552cb799'):
                raise RuntimeError('synthetic bootstrap source unavailable')
            spec = importlib.util.spec_from_file_location('synthetic_controller_bootstrap', source)
            if spec is None or spec.loader is None: raise RuntimeError('synthetic bootstrap unavailable')
            bootstrap = importlib.util.module_from_spec(spec); spec.loader.exec_module(bootstrap)
            os.environ['CATALOG_BOOTSTRAP_SYNTHETIC'] = '1'
            print('STAGE synthetic transition and rollback boundaries', flush=True)
            for boundary in (1, 2, 3):
                fixture = Path(tempfile.mkdtemp(prefix='cf-bootstrap-test-', dir='/tmp'))
                os.chmod(fixture, 0o700)
                def write_private(path, data):
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, 'wb') as stream: stream.write(data)
                    os.chmod(path, 0o600)
                write_private(fixture / '.synthetic-controller-root', bootstrap.MARKER)
                for directory in ('state', 'installed', 'approved-stage'):
                    (fixture / directory).mkdir(mode=0o700)
                write_private(fixture / 'state/deploy.lock', b'')
                for name, old, new in zip(bootstrap.NAMES, bootstrap.OLD, bootstrap.NEW):
                    write_private(fixture / 'installed' / name, old)
                    write_private(fixture / 'approved-stage' / name, new)
                (root / 'transition-path').write_text(str(fixture), encoding='ascii')
                try:
                    bootstrap.install_fixture(str(fixture), fail_after=boundary)
                except RuntimeError:
                    pass
                else:
                    raise RuntimeError('synthetic transition did not stop at boundary')
                def require_prefix(new_count):
                    values = [(fixture / 'installed' / name).read_bytes() for name in bootstrap.NAMES]
                    expected = [bootstrap.NEW[i] if i < new_count else bootstrap.OLD[i]
                                for i in range(len(bootstrap.NAMES))]
                    if values != expected: raise RuntimeError('unexpected synthetic transition boundary')
                require_prefix(boundary)
                exercise('denied', counts)
                # Model the lock loss that occurs after a crash: the durable
                # closed marker must deny new entrants even without EX flock.
                # This is not a real reboot or proof of filesystem durability.
                fcntl.flock(gate, fcntl.LOCK_UN)
                exercise('denied', counts)
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for restored in range(1, boundary + 1):
                    try:
                        bootstrap.rollback_fixture(str(fixture), fail_after=1)
                    except RuntimeError:
                        pass
                    else:
                        raise RuntimeError('synthetic rollback did not stop at boundary')
                    require_prefix(boundary - restored)
                    exercise('denied', counts)
                    fcntl.flock(gate, fcntl.LOCK_UN)
                    exercise('denied', counts)
                    fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                bootstrap.rollback_fixture(str(fixture))
                if any((fixture / 'installed' / name).read_bytes() != old
                       for name, old in zip(bootstrap.NAMES, bootstrap.OLD)):
                    raise RuntimeError('synthetic predecessor not restored')
                exercise('denied', counts)
            print('PASS synthetic transition boundaries under modeled admission closure', flush=True)
        else:
            print('SKIP synthetic transition integration not requested', flush=True)
        (root / 'closed').unlink()
        fcntl.flock(gate, fcntl.LOCK_UN)
        exercise('allowed', counts)
        print('PASS synthetic four-entry admission and in-flight exclusion', flush=True)
    finally:
        if gate is not None: os.close(gate)
        if holder_proc is not None and holder_proc.poll() is None:
            (root / 'release').touch(exist_ok=True)
            try: holder_proc.wait(timeout=15)
            except subprocess.TimeoutExpired: holder_proc.kill(); holder_proc.wait(timeout=5)
        if loaded:
            print('STAGE synthetic cleanup', flush=True)
            # Verify all owned unit files before operating on their names.
            for path, content in paths.items():
                st = path.lstat()
                if path.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or path.read_text(encoding='ascii') != content:
                    raise RuntimeError('synthetic unit identity changed')
            command(['/usr/bin/systemctl', 'stop', sockunit], timeout=30)
            if (output(['/usr/bin/systemctl', 'list-jobs', '--no-legend', '--no-pager', sockunit]).strip() or
                    output(['/usr/bin/systemctl', 'show', sockunit, '--property=ActiveState', '--value']).strip() != 'inactive' or
                    not Path('/sys/fs/cgroup/cgroup.controllers').is_file()):
                raise RuntimeError('synthetic socket not quiescent')
            def instances():
                raw = output(['/usr/bin/systemctl', 'list-units', '--all', '--plain', '--no-legend',
                              '--no-pager', prefix + '@*.service'])
                result = []
                for row in raw.splitlines():
                    name = row.split()[0]
                    if not re.fullmatch(re.escape(prefix) + r'@[A-Za-z0-9_.:-]+\.service', name):
                        raise RuntimeError('unexpected synthetic socket instance')
                    fragment = output(['/usr/bin/systemctl', 'show', name, '--property=FragmentPath', '--value']).strip()
                    if fragment != '/run/systemd/system/' + socketservice:
                        raise RuntimeError('synthetic socket instance identity changed')
                    result.append(name)
                return result
            instance_names = instances()
            slice_root = Path('/sys/fs/cgroup/system.slice')
            for child in slice_root.iterdir():
                if child.name.startswith(prefix + '@') and child.name not in instance_names:
                    raise RuntimeError('untracked synthetic instance cgroup')
            for name in instance_names:
                values = output(['/usr/bin/systemctl', 'show', name, '--property=Slice',
                                 '--property=ControlGroup']).splitlines()
                props = dict(line.split('=', 1) for line in values if '=' in line)
                if (props.get('Slice') != 'system.slice' or
                        props.get('ControlGroup') not in ('', '/system.slice/' + name)):
                    raise RuntimeError('unexpected synthetic socket cgroup')
            for name in (deploy, recover, condition, holder, *instance_names):
                command(['/usr/bin/systemctl', 'stop', name], timeout=30)
            checked = (deploy, recover, condition, holder, *instance_names)
            for name in checked:
                until = time.monotonic() + 15
                while output(['/usr/bin/systemctl', 'list-jobs', '--no-legend', '--no-pager', name]).strip():
                    if time.monotonic() >= until: raise RuntimeError('synthetic job remains')
                    time.sleep(.05)
                properties = output(['/usr/bin/systemctl', 'show', name, '--property=ActiveState',
                                     '--property=MainPID', '--property=ControlGroup', '--property=Slice']).splitlines()
                props = dict(line.split('=', 1) for line in properties if '=' in line)
                if (props.get('ActiveState') not in ('inactive', 'failed') or props.get('MainPID') != '0' or
                        props.get('Slice') != 'system.slice' or
                        props.get('ControlGroup') not in ('', '/system.slice/' + name)):
                    raise RuntimeError('synthetic unit remains active')
                tree = Path('/sys/fs/cgroup/system.slice') / name
                if tree.exists():
                    if tree.is_symlink() or not tree.is_dir(): raise RuntimeError('invalid synthetic cgroup')
                    for directory, dirs, _ in os.walk(tree, followlinks=False):
                        if any((Path(directory) / item).is_symlink() for item in dirs):
                            raise RuntimeError('invalid synthetic cgroup child')
                        if (Path(directory) / 'cgroup.procs').read_text(encoding='ascii').split():
                            raise RuntimeError('synthetic cgroup still has processes')
            if set(instances()) - set(instance_names): raise RuntimeError('new synthetic socket instance')
            for child in slice_root.iterdir():
                if child.name.startswith(prefix + '@') and child.name not in instance_names:
                    raise RuntimeError('new synthetic instance cgroup')
            for path in paths: path.unlink()
            command(['/usr/bin/systemctl', 'daemon-reload'])
            print('PASS synthetic unit cleanup', flush=True)
        elif paths:
            print('STAGE incomplete synthetic setup retained for VM disposal', flush=True)
        # Fixture files intentionally remain for disposal of the ephemeral VM.


if __name__ == '__main__':
    try: main()
    except Exception: raise SystemExit(1) from None
