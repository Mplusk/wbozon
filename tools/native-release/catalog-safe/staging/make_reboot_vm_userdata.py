"""Build cloud-init input for the disposable, networkless QEMU test guest."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
GUEST = HERE / 'reboot_vm_guest.py'
ACTUAL_GUEST = HERE / 'actual_pair_reboot_guest.py'
BOOTSTRAP = HERE.parent / 'controller_bootstrap_fixture.py'
ACTUAL_FIXTURE = HERE.parent / 'actual_pair_fixture.py'
ROOT = HERE.parents[3]
BASE = '24b35fb10ced2b9b9d68462894dccd662628c749'

DRIVER_UNIT = '''[Unit]
Description=Disposable synthetic reboot fixture
After=local-fs.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/cf-reboot-fixture/reboot_vm_guest.py
StandardOutput=journal+console
StandardError=journal+console
TimeoutStartSec=120
[Install]
WantedBy=multi-user.target
'''

ENTRY_UNIT = '''[Unit]
Description=Disposable synthetic controller admission
ConditionPathExists=!/var/lib/cf-reboot-fixture/closed
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/cf-reboot-fixture/reboot_vm_guest.py entry
'''

SETUP = '''#!/bin/sh
set -eu
systemctl daemon-reload
systemctl enable cf-reboot-driver.service
systemctl mask systemd-networkd-wait-online.service cloud-init-local.service cloud-init.service cloud-config.service cloud-final.service
systemctl start --no-block cf-reboot-driver.service
'''


def encoded(path, contents, permissions='0600'):
    if isinstance(contents, str): contents = contents.encode('utf-8')
    return {'path': path, 'owner': 'root:root', 'permissions': permissions,
            'encoding': 'b64', 'content': base64.b64encode(contents).decode('ascii')}


def main():
    args = sys.argv[1:]
    production_upgrade = len(args) == 2 and args[0] == '--production-upgrade'
    actual = len(args) == 2 and (args[0] == '--actual-pair' or production_upgrade)
    if actual: args = args[1:]
    if len(args) != 1: raise SystemExit('usage: make_reboot_vm_userdata.py [--actual-pair] OUTPUT')
    files = [
        encoded('/etc/cf-reboot-fixture-only', 'disposable-qemu-only\n'),
        encoded('/usr/local/lib/cf-reboot-fixture/reboot_vm_guest.py',
                ((HERE / 'upgrade_reboot_guest.py') if production_upgrade else ACTUAL_GUEST if actual else GUEST).read_bytes()),
        encoded('/etc/systemd/system/cf-reboot-driver.service', DRIVER_UNIT, '0644'),
        encoded('/etc/systemd/system/cf-reboot-entry.service', ENTRY_UNIT, '0644'),
        encoded('/usr/local/sbin/cf-reboot-setup', SETUP, '0700'),
    ]
    if actual:
        if production_upgrade:
            files.append(encoded('/usr/local/lib/cf-reboot-fixture/controller_upgrade.py',
                                 (HERE.parent / 'controller_upgrade.py').read_bytes()))
        commit = os.environ.get('GITHUB_SHA', '')
        if not re.fullmatch('[0-9a-f]{40}', commit): raise ValueError('Exact candidate commit required')
        files.append(encoded('/usr/local/lib/cf-reboot-fixture/actual_pair_fixture.py', ACTUAL_FIXTURE.read_bytes()))
        for label, revision in (('old', BASE), ('new', commit)):
            for filename, source in (('cd.py', 'tools/native-release/cd.py'),
                                     ('restore_controller.py', 'tools/yandex-backup/restore_controller.py')):
                data = subprocess.run(['git', 'show', revision + ':' + source], cwd=ROOT,
                                      check=True, stdout=subprocess.PIPE).stdout
                files.append(encoded('/usr/local/lib/cf-reboot-fixture/' + label + '-' + filename, data))
    else:
        files.append(encoded('/usr/local/lib/cf-reboot-fixture/controller_bootstrap_fixture.py', BOOTSTRAP.read_bytes()))
    config = {
        'hostname': 'cf-disposable-reboot-fixture',
        'manage_etc_hosts': False,
        'ssh_pwauth': False,
        'disable_root': True,
        'write_files': files,
        'runcmd': [['/usr/local/sbin/cf-reboot-setup']],
    }
    Path(args[0]).write_text('#cloud-config\n' + json.dumps(config) + '\n', encoding='utf-8')


if __name__ == '__main__': main()
