"""Build cloud-init input for the disposable, networkless QEMU test guest."""
import base64
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
GUEST = HERE / 'reboot_vm_guest.py'
BOOTSTRAP = HERE.parent / 'controller_bootstrap_fixture.py'

DRIVER_UNIT = '''[Unit]
Description=Disposable synthetic reboot fixture
After=local-fs.target
RequiresMountsFor=/tmp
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
mkdir -m 0700 /var/lib/cf-reboot-fixture-tmp
mount --bind /var/lib/cf-reboot-fixture-tmp /tmp
printf '%s\\n' '/var/lib/cf-reboot-fixture-tmp /tmp none bind 0 0' >> /etc/fstab
systemctl daemon-reload
systemctl enable cf-reboot-driver.service
systemctl start --no-block cf-reboot-driver.service
'''


def encoded(path, contents, permissions='0600'):
    if isinstance(contents, str): contents = contents.encode('utf-8')
    return {'path': path, 'owner': 'root:root', 'permissions': permissions,
            'encoding': 'b64', 'content': base64.b64encode(contents).decode('ascii')}


def main():
    if len(sys.argv) != 2: raise SystemExit('usage: make_reboot_vm_userdata.py OUTPUT')
    config = {
        'hostname': 'cf-disposable-reboot-fixture',
        'manage_etc_hosts': False,
        'ssh_pwauth': False,
        'disable_root': True,
        'write_files': [
            encoded('/etc/cf-reboot-fixture-only', 'disposable-qemu-only\n'),
            encoded('/usr/local/lib/cf-reboot-fixture/reboot_vm_guest.py', GUEST.read_bytes()),
            encoded('/usr/local/lib/cf-reboot-fixture/controller_bootstrap_fixture.py', BOOTSTRAP.read_bytes()),
            encoded('/etc/systemd/system/cf-reboot-driver.service', DRIVER_UNIT, '0644'),
            encoded('/etc/systemd/system/cf-reboot-entry.service', ENTRY_UNIT, '0644'),
            encoded('/usr/local/sbin/cf-reboot-setup', SETUP, '0700'),
        ],
        'runcmd': [['/usr/local/sbin/cf-reboot-setup']],
    }
    Path(sys.argv[1]).write_text('#cloud-config\n' + json.dumps(config) + '\n', encoding='utf-8')


if __name__ == '__main__': main()
