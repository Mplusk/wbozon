"""Only for the disposable, networkless QEMU guest created by the CI fixture.

This exercises the synthetic bootstrap across actual guest reboots. It is not
a production installer or proof that production entry points are fenced.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

UUID = 'cfe2026b-11aa-4c19-9ddd-001122334455'
STATE = Path('/var/lib/cf-reboot-fixture')
MARKER = STATE / 'closed'
COUNTER = STATE / 'entry-count'
DRIVER = STATE / 'driver-state.json'
FIXTURE_SOURCE = Path('/usr/local/lib/cf-reboot-fixture/controller_bootstrap_fixture.py')
FIXTURE_PARENT = Path('/var/lib/cf-reboot-bootstrap')


def assert_guest():
    uuid = Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower()
    if (os.geteuid() != 0 or uuid != UUID or
            Path('/etc/cf-reboot-fixture-only').read_text() != 'disposable-qemu-only\n'):
        raise RuntimeError('Not the disposable fixture guest')


def durable_bytes(path, data):
    tmp = path.with_name(path.name + '.new')
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb', closefd=False) as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def save(value):
    durable_bytes(DRIVER, (json.dumps(value, sort_keys=True) + '\n').encode())


def entry():
    """Executed by the synthetic systemd unit, not by the real application."""
    assert_guest()
    if MARKER.exists():
        raise RuntimeError('Synthetic entry bypassed durable closure')
    n = int(COUNTER.read_text()) if COUNTER.exists() else 0
    durable_bytes(COUNTER, (str(n + 1) + '\n').encode())


def verify_admission(expected):
    subprocess.run(['/usr/bin/systemctl', 'start', 'cf-reboot-entry.service'],
                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    actual = int(COUNTER.read_text()) if COUNTER.exists() else 0
    if actual != expected:
        raise RuntimeError('Unexpected synthetic admission')


def restart(state):
    state['previous_boot'] = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    save(state)
    print('CF_REBOOT_TEST_RESTART', state['boundary'], state['phase'], flush=True)
    subprocess.run(['/usr/bin/systemctl', '--no-block', 'reboot'], check=True, timeout=20)


def load_bootstrap():
    spec = importlib.util.spec_from_file_location('cf_synthetic_bootstrap', FIXTURE_SOURCE)
    if spec is None or spec.loader is None: raise RuntimeError('Synthetic fixture unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    os.environ['GITHUB_ACTIONS'] = 'true'
    os.environ['RUNNER_ENVIRONMENT'] = 'github-hosted'
    os.environ['CATALOG_BOOTSTRAP_SYNTHETIC'] = '1'
    os.environ['CATALOG_REBOOT_QEMU'] = '1'
    return module


def make_fixture(module):
    root = Path(tempfile.mkdtemp(prefix='cf-bootstrap-test-', dir=FIXTURE_PARENT))
    os.chmod(root, 0o700)
    def write(path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally: os.close(fd)
    write(root / '.synthetic-controller-root', module.MARKER)
    for directory in ('state', 'installed', 'approved-stage'):
        (root / directory).mkdir(mode=0o700)
    write(root / 'state/deploy.lock', b'')
    for name, old, new in zip(module.NAMES, module.OLD, module.NEW):
        write(root / 'installed' / name, old)
        write(root / 'approved-stage' / name, new)
    for directory in ('state', 'installed', 'approved-stage', '.'):
        fd = os.open(root / directory, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)
    return root


def main():
    assert_guest()
    STATE.mkdir(mode=0o700, exist_ok=True)
    FIXTURE_PARENT.mkdir(mode=0o700, exist_ok=True)
    module = load_bootstrap()
    state = json.loads(DRIVER.read_text()) if DRIVER.exists() else {'boundary': 1, 'phase': 'prepare', 'allowed': 0}
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if 'previous_boot' in state and state['previous_boot'] == boot:
        raise RuntimeError('Guest did not actually reboot')
    if state['phase'] == 'prepare':
        durable_bytes(MARKER, b'closed\n')
        verify_admission(state['allowed'])
        fixture = make_fixture(module)
        state['fixture'] = str(fixture)
        try:
            module.install_fixture(str(fixture), fail_after=state['boundary'])
        except RuntimeError:
            pass
        else:
            raise RuntimeError('Expected synthetic interruption absent')
        state['phase'] = 'rollback'
        restart(state)
        return
    if state['phase'] != 'rollback' or not MARKER.exists():
        raise RuntimeError('Synthetic recovery state invalid')
    verify_admission(state['allowed'])
    fixture = Path(state['fixture'])
    if fixture.parent != FIXTURE_PARENT or not fixture.name.startswith('cf-bootstrap-test-'):
        raise RuntimeError('Synthetic fixture path invalid')
    values = [(fixture / 'installed' / name).read_bytes() for name in module.NAMES]
    for index, value in enumerate(values):
        if value not in (module.OLD[index], module.NEW[index]): raise RuntimeError('Unknown synthetic generation')
    remaining = sum(value == module.NEW[index] for index, value in enumerate(values))
    if remaining:
        try:
            module.rollback_fixture(str(fixture), fail_after=1)
        except RuntimeError:
            pass
        else:
            raise RuntimeError('Expected synthetic rollback interruption absent')
        if not state.get('rollback_rebooted'):
            state['rollback_rebooted'] = True
            restart(state)
            return
        # Other interruption boundaries are resumed in this boot; the first
        # interruption for each scenario was also followed by a real reboot.
        state.pop('previous_boot', None)
        save(state)
        return main()
    module.rollback_fixture(str(fixture))
    if [(fixture / 'installed' / name).read_bytes() for name in module.NAMES] != list(module.OLD):
        raise RuntimeError('Synthetic predecessor not restored')
    MARKER.unlink()
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)
    state['allowed'] += 1
    verify_admission(state['allowed'])
    state['boundary'] += 1
    state['phase'] = 'prepare'
    state.pop('previous_boot', None)
    state.pop('fixture', None)
    state.pop('rollback_rebooted', None)
    save(state)
    if state['boundary'] <= 3:
        return main()
    print('CF_REBOOT_TEST_PASS three transitions and interrupted rollbacks', flush=True)
    subprocess.run(['/usr/bin/systemctl', '--no-block', 'poweroff'], check=True, timeout=20)


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['entry']:
            entry()
        elif not sys.argv[1:]:
            main()
        else:
            raise RuntimeError('Invalid fixture argument')
    except Exception:
        traceback.print_exc()
        print('CF_REBOOT_TEST_FAIL', flush=True)
        # Do not execute even poweroff unless the disposable guest identity was verified.
        try:
            assert_guest()
            subprocess.run(['/usr/bin/systemctl', '--no-block', 'poweroff'], timeout=20, check=False)
        finally:
            raise SystemExit(1)
