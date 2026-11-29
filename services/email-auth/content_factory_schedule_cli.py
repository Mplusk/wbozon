"""One-time operator bootstrap for the isolated schedule credential.

Run only as the portal administrator during the planned cutover, with the
portal schedule flags disabled and a consistent vault backup. An unknown
outcome must be reconciled before attempting any subsequent provisioning.
"""
import hashlib
import hmac
import os
import sqlite3
import stat
import sys
from contextlib import closing

import content_factory
import content_factory_gateway_wiring
import content_factory_live_schedule as schedule
from content_factory_fence import Fence
from portal import Vault

VAULT_PATH = '/var/lib/3dprinta-portal/vault.sqlite'
KEY_PATH = '/run/credentials/3dprinta-portal.service/vault-key'
FENCE_DIR = '/var/lib/3dprinta-portal/schedule-private'
FENCE_PATH = FENCE_DIR + '/provision-fence.sqlite'
CREDENTIAL_ID = 'cfSchedClaimV01'
OWNER = 'local-schedule-operator'


def prepare_fence_directory(path=FENCE_PATH):
    if path != FENCE_PATH: raise ValueError('Invalid fence path')
    try:
        os.mkdir(FENCE_DIR, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(FENCE_DIR)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError('Invalid schedule state directory')
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise PermissionError('Invalid schedule fence file')
    finally:
        os.close(fd)


def bootstrap(vault, fence, read_workflow, provision):
    """Initialize once and provision once. Only status strings are returned."""
    if not callable(read_workflow) or not callable(provision): raise ValueError('Invalid adapter')
    with closing(sqlite3.connect(fence.path, timeout=5)) as db:
        previous = db.execute("SELECT 1 FROM fence_audit WHERE target='factory-schedule' AND event='dispatching' LIMIT 1").fetchone()
    if previous:
        return 'reconciliation_required'
    workflow = read_workflow()
    observed = schedule.published_workflow_schedule(workflow)
    current = schedule.read(vault)
    if current is None:
        schedule.initialize_from_published_workflow(vault, workflow)
    else:
        # Cutover can resume after local initialization but only if live values
        # remain the exact schedule checked at the start of this migration.
        if current != {'revision': 1, **observed}:
            raise ValueError('Initialized schedule differs')
    if vault.read(schedule.CLAIM_TOKEN_SLOT) is None:
        schedule.create_claim_token(vault)
    schedule.activate_runtime(vault)
    credential = vault.read(schedule.CLAIM_TOKEN_SLOT)
    token = credential.get('token') if isinstance(credential, dict) else None
    if not isinstance(token, str): raise ValueError('Claim credential unavailable')
    binding = {'credential_id': CREDENTIAL_ID, 'token': token}
    fence.arm(lambda: True)
    proposal = fence.prepare(OWNER, 'credential', 'factory-schedule', binding)
    return fence.dispatch(proposal, OWNER, binding, lambda: provision(CREDENTIAL_ID, proposal))


def main():
    if sys.argv[1:] != ['bootstrap']:
        print('invalid_request')
        return 2
    try:
        with open(KEY_PATH, 'rb') as handle:
            key = handle.read(33)
        if len(key) != 32 or not os.path.isfile(VAULT_PATH): raise ValueError('Vault unavailable')
        vault = Vault(VAULT_PATH, key)
        fence_key = hmac.new(key, b'content-factory-schedule-fence-v1', hashlib.sha256).digest()
        prepare_fence_directory()
        fence = Fence(FENCE_PATH, fence_key)
        read_token = content_factory._token(vault)
        if not read_token: raise ValueError('Read credential unavailable')
        write_token = content_factory_gateway_wiring.token_reader(vault)()
        result = bootstrap(vault, fence,
            lambda: content_factory._request('workflows/' + schedule.FACTORY_ID, read_token),
            lambda ident, proposal: schedule.provision_claim_credential(vault, write_token, ident, proposal))
        print(result)
        return 0 if result == 'accepted_unconfirmed' else 1
    except Exception:
        print('unavailable')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
