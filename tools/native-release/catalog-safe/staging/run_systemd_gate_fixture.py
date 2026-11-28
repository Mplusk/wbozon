"""Read actual systemd properties in a disposable GitHub-hosted VM only.

This creates only synthetic files with the proposed catalog unit names, never
enables or starts the units, and must not run on a real or self-hosted machine.
"""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys


def command(args, *, allow_failure=False):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            timeout=20, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'})
    if result.returncode and not allow_failure:
        # Commands inspect only synthetic unit names and never read token bytes.
        if args[0] == '/usr/bin/busctl': print('SYNTHETIC BUS ERROR', result.stderr.strip()[:300], flush=True)
        raise RuntimeError('Synthetic systemd command failed')
    return result.stdout


def main():
    if (sys.platform != 'linux' or os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true' or
            os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or os.environ.get('CF_SYSTEMD_GATE_SYNTHETIC') != '1'):
        raise ValueError('Disposable hosted VM required')
    source = Path('/var/lib/cf-systemd-gate-source')
    info = source.lstat()
    if source.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Untrusted synthetic sources')
    sys.path.insert(0, str(source))
    import systemd_gate as gate
    pins = {
        gate.SERVICE: 'b8211251620acc46d3d8d1468d363ef3cbecef6061e8452e3908476451a73cd7',
        gate.TIMER: '2edee21cb48a9d4be557adc6d741f7d347f8e2f8146d52e73677248c87a7626f',
        'trigger.py': '0ac00c18fda4e00bcaa25f332185375327cabc9e23ec4c995b2955f0fe4eb348',
    }
    source_bytes = {}
    for name, digest in pins.items():
        path = source / name
        st = path.lstat()
        if (path.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or
                stat.S_IMODE(st.st_mode) != 0o600):
            raise ValueError('Untrusted synthetic source')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest: raise ValueError('Synthetic source digest differs')
        source_bytes[name] = raw
    probe = subprocess.run(['/usr/bin/busctl', '--no-pager', 'list'], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10,
                           env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'})
    if probe.returncode:
        # Only this disposable VM is affected; do not copy this setup to a server.
        command(['/usr/bin/systemctl', 'start', 'dbus.service'])
    def read(unit, fields):
        raw = command(['/usr/bin/systemctl', 'show', '--all', unit, '--property=' + ','.join(fields)], allow_failure=True)
        result = {}
        for line in raw.splitlines():
            if '=' in line:
                name, value = line.split('=', 1)
                if name in fields:
                    if name in result: raise RuntimeError('Duplicate synthetic property')
                    result[name] = value
        hooks = ('ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost')
        if unit == gate.SERVICE and (('LoadCredential' in fields and result.get('LoadCredential') == '[unprintable]') or
                                     any(name in fields and name not in result for name in hooks)):
            # Keep a D-Bus reference while querying: an inactive unit can be
            # garbage-collected between two independent busctl processes.
            import dbus
            bus = dbus.SystemBus()
            manager = dbus.Interface(bus.get_object('org.freedesktop.systemd1', '/org/freedesktop/systemd1'),
                                     'org.freedesktop.systemd1.Manager')
            unit_path = str(manager.LoadUnit(unit))
            if not unit_path.startswith('/org/freedesktop/systemd1/unit/'):
                raise RuntimeError('Synthetic unit D-Bus path unavailable')
            manager.RefUnit(unit)
            try:
                props = dbus.Interface(bus.get_object('org.freedesktop.systemd1', unit_path),
                                       'org.freedesktop.DBus.Properties')
                if 'LoadCredential' in fields:
                    credential = [(str(item[0]), str(item[1])) for item in
                                  props.Get('org.freedesktop.systemd1.Service', 'LoadCredential')]
                    if len(credential) != 1: raise RuntimeError('Synthetic credential mapping unavailable')
                    result['LoadCredential'] = credential[0][0] + ':' + credential[0][1]
                for name in hooks:
                    if name in fields and name not in result:
                        value = props.Get('org.freedesktop.systemd1.Service', name)
                        result[name] = '' if len(value) == 0 else 'configured'
            finally:
                manager.UnrefUnit(unit)
        return result
    def jobs(unit):
        return command(['/usr/bin/systemctl', 'list-jobs', '--no-legend', '--no-pager', unit], allow_failure=True).strip()
    gate.absent(read, jobs)
    targets = {
        Path(gate.ROOT) / gate.SERVICE: source_bytes[gate.SERVICE],
        Path(gate.ROOT) / gate.TIMER: source_bytes[gate.TIMER],
        Path(gate.TRIGGER): source_bytes['trigger.py'],
    }
    token_dir = Path(gate.TOKEN).parent
    trigger_parent = Path(gate.TRIGGER).parent
    created_trigger_parent = False
    if not trigger_parent.exists():
        trigger_parent.mkdir(mode=0o755)
        created_trigger_parent = True
    if token_dir.exists() or token_dir.is_symlink(): raise ValueError('Synthetic credential path already exists')
    for path in targets:
        if path.exists() or path.is_symlink(): raise ValueError('Synthetic target already exists')
    written = {}
    loaded = False
    try:
        for path, raw in targets.items():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
            with os.fdopen(fd, 'wb') as out: out.write(raw)
            written[path] = raw
        token_dir.mkdir(mode=0o755)
        token = token_dir / 'token'
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, 'wb') as out: out.write(b'synthetic-systemd-token-only')
        written[token] = b'synthetic-systemd-token-only'
        command(['/usr/bin/systemctl', 'daemon-reload']); loaded = True
        try:
            gate.preactivation(read, jobs)
        except Exception:
            # Only synthetic unit metadata is printed; no token values.
            for unit, fields in ((gate.SERVICE, gate.SERVICE_FIELDS), (gate.TIMER, gate.TIMER_FIELDS)):
                print('SYNTHETIC UNIT', unit, read(unit, fields), flush=True)
            raise
        print('PASS synthetic exact unit files and effective systemd properties', flush=True)
    finally:
        if loaded:
            for unit in (gate.SERVICE, gate.TIMER):
                if read(unit, ('ActiveState',)).get('ActiveState') != 'inactive' or jobs(unit):
                    raise RuntimeError('Synthetic unit unexpectedly active')
            for path, expected in written.items():
                st = path.lstat()
                if path.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1 or path.read_bytes() != expected:
                    raise RuntimeError('Synthetic file identity changed')
            for path in written: path.unlink()
            token_dir.rmdir()
            if created_trigger_parent: trigger_parent.rmdir()
            command(['/usr/bin/systemctl', 'daemon-reload'])
            print('PASS synthetic unit cleanup', flush=True)
        # Partial setup is retained for destruction with the disposable VM.


if __name__ == '__main__': main()
