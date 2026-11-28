"""Use the exact prior Host module with the proposed restore controller.

Read-only Git source plus temporary synthetic cgroup files; no live unit or
controller is touched. Run in a fresh interpreter to avoid module-cache reuse.
"""
import hashlib
import importlib
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
BASE = '24b35fb10ced2b9b9d68462894dccd662628c749'
OLD_HOST_SHA = '7c4efc42183376c3b4a8ef908a2cfe52a9ef1d7833fb44b6489d9a2c7db1954a'


def main():
    raw = subprocess.run(['git', 'show', BASE + ':tools/native-release/release_host.py'],
                         cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout
    if hashlib.sha256(raw).hexdigest() != OLD_HOST_SHA:
        raise RuntimeError('Prior controller differs from expected bytes')
    with tempfile.TemporaryDirectory(prefix='cf-old-controller-') as tmp:
        root = Path(tmp)
        (root / 'release_host.py').write_bytes(raw)
        sys.path[:0] = [str(root), str(ROOT / 'tools/native-release'), str(ROOT / 'tools/yandex-backup')]
        host_module = importlib.import_module('release_host')
        restore = importlib.import_module('restore_controller')
        if Path(host_module.__file__).resolve() != (root / 'release_host.py').resolve():
            raise RuntimeError('Previous controller module was not selected')
        host = host_module.Host.__new__(host_module.Host)
        host.unit = 'cf-previous-controller-test.service'
        host.settled = lambda: None
        host.props = lambda: {'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': ''}
        if hasattr(host, 'portal_quiescent'):
            raise RuntimeError('Expected predecessor without new method')
        cgroups = root / 'cgroups'
        tree = cgroups / 'system.slice' / host.unit
        tree.mkdir(parents=True)
        (cgroups / 'cgroup.controllers').write_text('cpu memory')
        (tree / 'cgroup.procs').write_text('')
        with patch.object(restore, 'Path', side_effect=lambda p: cgroups if p == '/sys/fs/cgroup' else Path(p)), \
                patch.object(restore, 'unit_properties', return_value={'Slice': 'system.slice'}):
            restore._portal_quiescent(host)
            (tree / 'cgroup.procs').write_text('123\n')
            try:
                restore._portal_quiescent(host)
            except host_module.ReleaseError:
                pass
            else:
                raise RuntimeError('Previous Host accepted a non-empty synthetic cgroup')
    print('PASS exact predecessor Host import with proposed restore barrier')


if __name__ == '__main__': main()
