"""Operator-only schedule bootstrap using an ephemeral n8n credential import.

Run only during a verified cutover after backing up the vault. Metadata checks
never read n8n credential data. Unknown import outcomes require reconciliation.
"""
try:
    import fcntl
except ImportError:
    fcntl = None
import hashlib
import hmac
import json
import os
try:
    import grp
except ImportError:
    grp = None
try:
    import pwd
except ImportError:
    pwd = None
import re
import stat
import subprocess
import sys

import content_factory
import content_factory_live_schedule as schedule
import content_factory_schedule_cli as setup
from content_factory_fence import Fence
from portal import Vault

PROJECT = 'Z7rmhEV6TsHAcupb'
CONTAINER = 'n8n-n8n-1'
DB_CONTAINER = 'n8n-postgres-1'
LOCK_PATH = '/run/lock/3dprinta-schedule-provision.lock'


def export_payload(kind):
    """Export to an anonymous pipe as the vault owner, never to a terminal."""
    if pwd is None or os.geteuid() != pwd.getpwnam('wbozon-portal').pw_uid or not stat.S_ISFIFO(os.fstat(1).st_mode):
        raise PermissionError('Private pipe required')
    with open(setup.KEY_PATH, 'rb') as handle: key = handle.read(33)
    if len(key) != 32: raise ValueError('Vault unavailable')
    vault = Vault(setup.VAULT_PATH, key)
    if kind != 'claim': raise ValueError('Invalid credential kind')
    item = vault.read(schedule.CLAIM_TOKEN_SLOT)
    token = item.get('token') if isinstance(item, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token): raise ValueError('Token unavailable')
    data = {'template': json.dumps({'headers': {'Authorization': 'Bearer {{api_key}}'}}, separators=(',', ':')),
            'placeholderDefs': json.dumps([{'name':'api_key','title':'Schedule claim token','type':'password'}], separators=(',', ':')),
            'placeholderValues': json.dumps({'api_key':token}, separators=(',', ':')),
            'serviceHost':'3dprinta.shop','serviceOrigin':'https://3dprinta.shop'}
    payload = [{'id':setup.CREDENTIAL_ID, 'name':'SIDZEN CF Schedule Claim',
                'type':'httpTemplatedCustomAuth', 'data':data}]
    sys.stdout.write(json.dumps(payload, separators=(',', ':')))
    sys.stdout.flush()


def metadata(sql):
    result = subprocess.run(['docker','exec',DB_CONTAINER,'psql','-U','n8n','-d','n8n',
                             '-At','-v','ON_ERROR_STOP=1','-c',sql],
                            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=10,check=True)
    return result.stdout.decode('ascii').strip()


def import_once(ident, proposal):
    destinations = {setup.CREDENTIAL_ID:('claim', 'SIDZEN CF Schedule Claim', 'httpTemplatedCustomAuth')}
    if ident not in destinations or not re.fullmatch(r'[A-Za-z0-9_-]{16,64}', proposal):
        raise ValueError('Invalid destination')
    kind, name, credential_type = destinations[ident]
    # Fixed SQL reads only identity/type/ownership metadata, never credential data.
    if metadata("SELECT count(*) FROM credentials_entity WHERE id='" + ident + "'") != '0': return 'unknown'
    if metadata("SELECT count(*) FROM project WHERE id='Z7rmhEV6TsHAcupb'") != '1': return 'unknown'
    shell = ('set -eu; umask 077; d=$(mktemp -d /dev/shm/cf-schedule-XXXXXXXX); '
             'f="$d/input"; writer=""; '
             'trap \'if [ -n "$writer" ]; then kill "$writer" 2>/dev/null || :; wait "$writer" 2>/dev/null || :; fi; '
             'rm -f "$f"; rmdir "$d"\' EXIT; '
             'mkfifo -m 600 "$f"; exec 3<&0; '
             'timeout 40s sh -c \'cat <&3 > "$1"\' sh "$f" & writer=$!; '
             'timeout 40s n8n import:credentials --input="$f" --projectId=Z7rmhEV6TsHAcupb; '
             'wait "$writer"; writer=""')
    exporter = subprocess.Popen(['sudo','-n','-u','wbozon-portal','-g','wbozon-release',sys.executable,os.path.abspath(__file__),'export-' + kind],
                                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    try:
        result = subprocess.run(['docker','exec','-i',CONTAINER,'sh','-c',shell],stdin=exporter.stdout,
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=45,check=False)
        exporter.stdout.close()
        if exporter.wait(timeout=5) != 0 or result.returncode != 0: return 'unknown'
    except Exception:
        exporter.kill()
        exporter.wait(timeout=5)
        return 'unknown'
    check = ("SELECT count(*) FROM credentials_entity c JOIN shared_credentials s ON c.id=s.\"credentialsId\" "
             "WHERE c.id='" + ident + "' AND c.name='" + name + "' "
             "AND c.type='" + credential_type + "' AND s.\"projectId\"='Z7rmhEV6TsHAcupb'")
    return 'accepted_unconfirmed' if metadata(check) == '1' else 'unknown'


def main():
    if sys.argv[1:] == ['export-claim']:
        try: export_payload(sys.argv[1].removeprefix('export-')); return 0
        except Exception: return 1
    args = sys.argv[1:]
    edit = len(args) == 2 and args[0] == 'enable-edit' and re.fullmatch(r'[0-9a-f]{64}', args[1])
    if (args != ['bootstrap'] and not edit) or fcntl is None or grp is None or os.geteuid() != 0:
        print('invalid_request'); return 2
    try:
        lock = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o077: raise PermissionError()
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            identity = pwd.getpwnam('wbozon-portal')
            release_gid = grp.getgrnam('wbozon-release').gr_gid
            os.setegid(release_gid)
            os.seteuid(identity.pw_uid)
            try:
                with open(setup.KEY_PATH,'rb') as handle: key = handle.read(33)
                if len(key) != 32 or not os.path.isfile(setup.VAULT_PATH): raise ValueError()
                vault = Vault(setup.VAULT_PATH,key)
                token = content_factory._token(vault)
                if not token: raise ValueError()
                if edit:
                    workflow = content_factory._request('workflows/'+schedule.FACTORY_ID,token)
                    schedule.activate_edit_for_reviewed_graph(vault, workflow, args[1])
                    outcome = 'verified'
                else:
                    fence_key = hmac.new(key,b'content-factory-schedule-fence-v1',hashlib.sha256).digest()
                    setup.prepare_fence_directory()
                    fence = Fence(setup.FENCE_PATH,fence_key)
                    def privileged_import(ident, proposal):
                        os.seteuid(0)
                        os.setegid(0)
                        try: return import_once(ident, proposal)
                        finally:
                            os.setegid(release_gid)
                            os.seteuid(identity.pw_uid)
                    outcome = setup.bootstrap(vault,fence,
                        lambda: content_factory._request('workflows/'+schedule.FACTORY_ID,token), privileged_import)
            finally:
                os.seteuid(0)
                os.setegid(0)
            print(outcome)
            return 0 if outcome in ('accepted_unconfirmed', 'verified') else 1
        finally:
            os.close(lock)
    except Exception:
        print('unavailable')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
