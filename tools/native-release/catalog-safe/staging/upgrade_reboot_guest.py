"""Exercise the controller installer across Linux reboots in its networkless QEMU guest."""
import os
from pathlib import Path
import subprocess
import sys
import traceback
from unittest.mock import patch

SOURCE = Path('/usr/local/lib/cf-reboot-fixture')
ROOT = Path('/var/lib/cf-upgrade-reboot')
STATE = ROOT / 'last-boot'
FILES = ('restore_controller.py', 'cd.py')


def sync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run():
    if (Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() != 'cfe2026b-11aa-4c19-9ddd-001122334455'
            or Path('/etc/cf-reboot-fixture-only').read_text() != 'disposable-qemu-only\n'):
        raise ValueError('Expected disposable QEMU guest')
    sys.path.insert(0, str(SOURCE))
    import controller_upgrade as installer
    installed, stage = ROOT / 'installed', ROOT / 'stage'
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if not ROOT.exists():
        ROOT.mkdir(mode=0o700)
        installed.mkdir(mode=0o755)
        stage.mkdir(mode=0o700)
        for name in FILES:
            (installed / name).write_bytes((SOURCE / ('old-' + name)).read_bytes().replace(b'\n', b'\r\n'))
            (installed / name).chmod(0o644)
            (stage / name).write_bytes((SOURCE / ('new-' + name)).read_bytes())
            (stage / name).chmod(0o600)
        os.sync()
    previous = STATE.read_text().splitlines() if STATE.exists() else []
    if boot in previous or len(previous) > 2:
        raise RuntimeError('Unexpected guest boot sequence')
    boundary = len(previous)
    for index, name in enumerate(FILES):
        expected = (stage / name).read_bytes() if index < boundary else (SOURCE / ('old-' + name)).read_bytes().replace(b'\n', b'\r\n')
        if (installed / name).read_bytes() != expected:
            raise RuntimeError('Unexpected on-disk controller after boot')
    def transition():
        installer.transition(installed, stage, validate=lambda: None, drain=lambda: None)
    if boundary == 2:
        transition()
        print('CF_UPGRADE_PASS verified exact installed pair after two guest reboots', flush=True)
        subprocess.run(['/usr/bin/systemctl', '--no-block', 'poweroff'], check=True)
        return
    pid = os.fork()
    if not pid:
        replace = installer._replace
        def interrupt(*args, **kwargs):
            replace(*args, **kwargs)
            os._exit(75)
        with patch.object(installer, '_replace', side_effect=interrupt):
            transition()
        os._exit(1)
    _, status = os.waitpid(pid, 0)
    if os.waitstatus_to_exitcode(status) != 75:
        raise RuntimeError('Expected controller interruption absent')
    STATE.write_text('\n'.join(previous + [boot]) + '\n')
    sync_path(STATE)
    sync_path(ROOT)
    print('CF_UPGRADE_RESTART', boundary + 1, flush=True)
    subprocess.run(['/usr/bin/systemctl', '--no-block', 'reboot'], check=True)


if __name__ == '__main__':
    try:
        run()
    except Exception:
        traceback.print_exc()
        print('CF_ACTUAL_PAIR_FAIL', flush=True)
        if Path('/etc/cf-reboot-fixture-only').is_file():
            subprocess.run(['/usr/bin/systemctl', '--no-block', 'poweroff'], check=False)
        raise SystemExit(1)
