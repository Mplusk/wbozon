"""Disposable QEMU guest: exact controller bytes across actual reboots.

Only the synthetic admission marker and private fixture are exercised. This
does not update, inspect or prove the live server's admission mechanisms.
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
PARENT = Path('/var/lib/cf-actual-pair-reboot')
SOURCE = Path('/usr/local/lib/cf-reboot-fixture')
MARKER, COUNTER, DRIVER = STATE / 'closed', STATE / 'entry-count', STATE / 'driver-state.json'


def assert_guest():
    if (os.geteuid() != 0 or Path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() != UUID or
            Path('/etc/cf-reboot-fixture-only').read_text() != 'disposable-qemu-only\n'):
        raise RuntimeError('Not the disposable fixture guest')


def sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def put(path, value, *, replace=False):
    target = path.with_name(path.name + '.new') if replace else path
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        rest = memoryview(value)
        while rest:
            count = os.write(fd, rest)
            if count <= 0: raise OSError('synthetic write failed')
            rest = rest[count:]
        os.fsync(fd)
    finally: os.close(fd)
    if replace: os.replace(target, path)
    sync(path.parent)


def save(state): put(DRIVER, (json.dumps(state, sort_keys=True) + '\n').encode(), replace=True)


def entry():
    assert_guest()
    if MARKER.exists(): raise RuntimeError('Synthetic entry bypassed closure')
    count = int(COUNTER.read_text()) if COUNTER.exists() else 0
    put(COUNTER, (str(count + 1) + '\n').encode(), replace=True)


def verify_admission(expected):
    subprocess.run(['/usr/bin/systemctl', 'start', 'cf-reboot-entry.service'], check=True,
                   timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if (int(COUNTER.read_text()) if COUNTER.exists() else 0) != expected:
        raise RuntimeError('Unexpected synthetic admission')


def restart(state):
    state['previous_boot'] = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    save(state)
    print('CF_ACTUAL_PAIR_RESTART', state['boundary'], state['phase'], flush=True)
    subprocess.run(['/usr/bin/systemctl', '--no-block', 'reboot'], check=True, timeout=20)


def load_fixture():
    spec = importlib.util.spec_from_file_location('cf_actual_pair', SOURCE / 'actual_pair_fixture.py')
    if spec is None or spec.loader is None: raise RuntimeError('Synthetic fixture unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    os.environ.update(GITHUB_ACTIONS='true', RUNNER_ENVIRONMENT='github-hosted',
                      CF_ACTUAL_PAIR_SYNTHETIC='1', CF_ACTUAL_PAIR_QEMU='1')
    return module


def make_fixture(module):
    root = Path(tempfile.mkdtemp(prefix='cf-actual-pair-', dir=PARENT))
    os.chmod(root, 0o700)
    for name in ('state', 'installed', 'old', 'new'): (root / name).mkdir(mode=0o700)
    put(root / '.synthetic-root', module.MARKER)
    put(root / 'closed', b'closed\n')
    put(root / 'state' / 'deploy.lock', b'')
    for name in module.NAMES:
        old = (SOURCE / ('old-' + name)).read_bytes().replace(b'\n', b'\r\n')
        new = (SOURCE / ('new-' + name)).read_bytes()
        put(root / 'old' / name, old)
        put(root / 'new' / name, new)
        put(root / 'installed' / name, old)
    sync(PARENT)
    return root


def main():
    assert_guest()
    STATE.mkdir(mode=0o700, exist_ok=True)
    PARENT.mkdir(mode=0o700, exist_ok=True)
    module = load_fixture()
    state = json.loads(DRIVER.read_text()) if DRIVER.exists() else {'boundary': 1, 'phase': 'prepare', 'allowed': 0}
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if state.get('previous_boot') == boot: raise RuntimeError('Guest did not actually reboot')
    if state['phase'] == 'prepare':
        put(MARKER, b'closed\n')
        verify_admission(state['allowed'])
        root = make_fixture(module)
        state['fixture'] = str(root)
        try: module.transition(str(root), fail_after=state['boundary'])
        except RuntimeError: pass
        else: raise RuntimeError('Expected transition interruption absent')
        state['phase'] = 'rollback'
        restart(state)
        return
    if not MARKER.exists(): raise RuntimeError('Synthetic closure was lost after reboot')
    verify_admission(state['allowed'])
    root = Path(state['fixture'])
    if root.parent != PARENT or not root.name.startswith('cf-actual-pair-'):
        raise RuntimeError('Invalid synthetic fixture')
    if state['phase'] == 'rollback':
        pair = module._state(root)
        expected = ((module.NEW_HASH[0], module.OLD_HASH[1]) if state['boundary'] == 1 else module.NEW_HASH)
        if pair != expected: raise RuntimeError('Interrupted transition bytes differ after reboot')
        try: module.rollback(str(root), fail_after=1)
        except RuntimeError: pass
        else: raise RuntimeError('Expected rollback interruption absent')
        state['phase'] = 'finish'
        restart(state)
        return
    if state['phase'] != 'finish': raise RuntimeError('Unknown synthetic recovery phase')
    module.rollback(str(root))
    if module._state(root) != module.OLD_HASH: raise RuntimeError('Exact predecessor not restored')
    MARKER.unlink()
    sync(STATE)
    state['allowed'] += 1
    verify_admission(state['allowed'])
    state['boundary'] += 1
    state['phase'] = 'prepare'
    state.pop('previous_boot', None)
    state.pop('fixture', None)
    save(state)
    if state['boundary'] <= 2: return main()
    print('CF_ACTUAL_PAIR_PASS two transitions and interrupted rollbacks', flush=True)
    subprocess.run(['/usr/bin/systemctl', '--no-block', 'poweroff'], check=True, timeout=20)


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['entry']: entry()
        elif not sys.argv[1:]: main()
        else: raise RuntimeError('Invalid fixture argument')
    except Exception:
        traceback.print_exc()
        print('CF_ACTUAL_PAIR_FAIL', flush=True)
        try:
            assert_guest()
            subprocess.run(['/usr/bin/systemctl', '--no-block', 'poweroff'], check=False, timeout=20)
        finally: raise SystemExit(1)
