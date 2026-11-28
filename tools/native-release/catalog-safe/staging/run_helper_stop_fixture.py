"""UNREVIEWED: disposable GitHub-hosted VM only; never a production installer."""
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def main():
    if (sys.platform != 'linux' or os.geteuid() != 0
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('CATALOG_SYNTHETIC_STAGING') != '1'):
        raise RuntimeError('Requires an explicitly enabled disposable GitHub-hosted VM')
    here = Path(__file__).resolve().parent
    repo = here.parents[3]
    native = repo / 'tools/native-release'
    sys.path.insert(0, str(native))
    from release_host import Host

    suffix = uuid.uuid4().hex
    unit = 'cf-catalog-staging-' + suffix + '.service'
    description = 'synthetic-catalog-staging-' + suffix
    temp_parent = Path(tempfile.gettempdir()).resolve(strict=True)
    root = Path(tempfile.mkdtemp(prefix='cf-catalog-staging-', dir=temp_parent))
    if (root.parent.resolve(strict=True) != temp_parent or not root.name.startswith('cf-catalog-staging-')
            or root.lstat().st_uid != 0 or stat.S_IMODE(root.lstat().st_mode) != 0o700):
        raise RuntimeError('Invalid fixture directory')
    marker = root / 'owner-marker'
    marker.write_text(suffix, encoding='ascii')
    service = root / 'service'
    service.mkdir(mode=0o700)
    files = ('content_factory_catalog_fetch.py', 'content_factory_catalog_helper.py',
             'content_factory_catalog_atomic.py')
    for name in files:
        source = repo / 'services/email-auth' / name
        if source.is_symlink() or not source.is_file(): raise RuntimeError('Invalid source')
        shutil.copyfile(source, service / name)
    shutil.copyfile(here / 'worker.py', service / 'worker.py')
    sentinel = root / 'helper-pid'
    template = (here / 'model_provider_fake.py').read_text(encoding='utf-8')
    if template.count('__SENTINEL_PATH__') != 1: raise RuntimeError('Invalid provider fixture')
    (service / 'content_factory_model_catalog.py').write_text(
        template.replace('__SENTINEL_PATH__', repr(str(sentinel))), encoding='utf-8')

    def systemctl(*args):
        return subprocess.run(['/usr/bin/systemctl', *args, unit], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=30).stdout.strip()

    if systemctl('show', '--property=LoadState', '--value') != 'not-found':
        raise RuntimeError('Fixture unit already exists')
    host = Host.__new__(Host)
    host.unit = unit
    launched = False
    cleanup_safe = False
    unit_path = Path('/run/systemd/system') / unit
    unit_text = ('[Unit]\nDescription=' + description + '\n[Service]\nType=exec\n'
                 'KillMode=mixed\nRestart=no\nPrivateNetwork=yes\nNoNewPrivileges=yes\n'
                 'TimeoutStopSec=15s\nExecStart=/usr/bin/python3 -I -B ' + str(service / 'worker.py') + '\n')
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(unit_path, flags, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream: stream.write(unit_text)
        subprocess.run(['/usr/bin/systemctl', 'daemon-reload'], check=True, timeout=30)
        launched = True

        def check_owner():
            if systemctl('show', '--property=Description', '--value') != description:
                raise RuntimeError('Fixture unit identity changed')
            fragment = systemctl('show', '--property=FragmentPath', '--value')
            if fragment != str(unit_path):
                raise RuntimeError('Unexpected fixture unit fragment')

        def wait_helper():
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if sentinel.is_file():
                    raw = sentinel.read_text(encoding='ascii')
                    if re.fullmatch(r'[1-9][0-9]*', raw): return int(raw)
                time.sleep(.1)
            raise RuntimeError('Synthetic helper did not start')

        def stop_and_check(pid, started_at):
            fd = os.pidfd_open(pid, 0)
            try:
                check_owner()
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                if poller.poll(0): raise RuntimeError('Helper already exited before stop')
                main = systemctl('show', '--property=MainPID', '--value')
                if not re.fullmatch(r'[1-9][0-9]*', main): raise RuntimeError('Invalid worker PID')
                proc = Path('/proc') / str(pid)
                def identity():
                    fields = (proc / 'stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()
                    return fields[1], fields[19]
                before = identity()
                if before[0] != main: raise RuntimeError('Helper has wrong parent')
                if (proc / 'cgroup').read_text(encoding='ascii').strip() != '0::/system.slice/' + unit:
                    raise RuntimeError('Helper is outside fixture cgroup')
                argv = (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
                expected = [b'-I', b'-B', os.fsencode(service / 'content_factory_catalog_helper.py'), main.encode('ascii')]
                if len(argv) != 5 or argv[1:] != expected or identity() != before or poller.poll(0):
                    raise RuntimeError('Helper identity changed before stop')
                if time.monotonic() - started_at >= 18:
                    raise RuntimeError('Fixture took too long before stop')
                host.stop()
                host.portal_quiescent()
                if not poller.poll(5000): raise RuntimeError('Helper survived portal stop')
                if time.monotonic() - started_at >= 18:
                    raise RuntimeError('Fixture exceeded helper timeout margin')
            finally:
                os.close(fd)

        check_owner()
        first_started_at = time.monotonic()
        systemctl('start')
        first_epoch = systemctl('show', '--property=InvocationID', '--value')
        if not re.fullmatch(r'[a-f0-9]{32}', first_epoch): raise RuntimeError('Invalid invocation')
        stop_and_check(wait_helper(), first_started_at)
        sentinel.unlink()
        second_started_at = time.monotonic()
        systemctl('start')
        check_owner()
        second_epoch = systemctl('show', '--property=InvocationID', '--value')
        if not re.fullmatch(r'[a-f0-9]{32}', second_epoch) or second_epoch == first_epoch:
            raise RuntimeError('Invocation did not change after restart')
        stop_and_check(wait_helper(), second_started_at)
        print('PASS synthetic helper stopped with service and fresh invocation')
    finally:
        if launched:
            check_owner()
            host.stop()
            host.portal_quiescent()
            unit_info = unit_path.lstat()
            if (unit_path.is_symlink() or not unit_path.is_file() or unit_info.st_uid != 0
                    or unit_info.st_nlink != 1 or unit_path.read_text(encoding='utf-8') != unit_text):
                raise RuntimeError('Fixture unit file changed')
            unit_path.unlink()
            subprocess.run(['/usr/bin/systemctl', 'daemon-reload'], check=True, timeout=30)
            cleanup_safe = True
        if cleanup_safe:
            if (root.parent.resolve(strict=True) != temp_parent or root.is_symlink()
                    or root.lstat().st_uid != 0 or marker.is_symlink()
                    or marker.read_text(encoding='ascii') != suffix):
                raise RuntimeError('Fixture ownership changed')
            allowed = set(files) | {'worker.py', 'content_factory_model_catalog.py'}
            if any(p.name not in allowed or p.is_symlink() or not p.is_file() for p in service.iterdir()):
                raise RuntimeError('Unexpected fixture files')
            for item in service.iterdir(): item.unlink()
            service.rmdir()
            if sentinel.exists():
                if sentinel.is_symlink() or not sentinel.is_file(): raise RuntimeError('Invalid sentinel')
                sentinel.unlink()
            marker.unlink()
            root.rmdir()


if __name__ == '__main__':
    main()
