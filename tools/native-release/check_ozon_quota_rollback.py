"""Replay activated-to-bridge rollback using only synthetic local data."""
import argparse
from pathlib import Path
import subprocess
import tempfile

WORKER = r'''
import sys, time, urllib.request
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import finance_gate, market_cooldown, market_transport, ozon_account_quota, ozon_act_jobs, ozon_act_runtime

directory = str(Path(sys.argv[2]) / 'finance')
creds = {'client_id': '123', 'api_key': 'synthetic-only'}
store = ozon_act_jobs.Store(directory, creds, AESGCM(b'v' * 32))
owner = 'a' * 64
if sys.argv[3] == 'active':
    quota = ozon_account_quota.Quota(directory, creds, activate=True)
    quota.record_429({'Retry-After': '120'})
    task = store.request({'date_from': '2026-12-01', 'date_to': '2026-12-27'}, owner)['task_id']
    claim = store.claim()
    wire = market_transport.Wire('ozon', creds, directory, time.monotonic() + 30)
    with ozon_act_runtime.worker(task, claim[2]['key']):
        with ozon_act_runtime.checkpoint(wire, 'synthetic', []) as (_, save):
            save({'completed': list(range(17))}, 60)
    result = {'items': [{'sku': 7}], 'source_complete': False, 'status': 'pending'}
    assert store.finish(task, claim[1], claim[2], result, 'retry_scheduled', 0)
    (Path(sys.argv[2]) / 'task').write_text(task, encoding='ascii')
else:
    task = (Path(sys.argv[2]) / 'task').read_text(encoding='ascii')
    assert ozon_account_quota.Quota(directory, creds, activate=False).check() >= 100
    calls = []
    request = urllib.request.Request('https://api-seller.ozon.ru/v1/seller/info')
    try:
        market_cooldown.request(directory, 'ozon', creds, request, lambda: calls.append(1), read_recovery=True)
    except finance_gate.GateError:
        pass
    else:
        raise AssertionError('Rollback ignored the active account cooldown')
    assert calls == []
    assert store.request({'task_id': task}, owner)['items'] == [{'sku': 7}]
    claim = store.claim()
    wire = market_transport.Wire('ozon', creds, directory, time.monotonic() + 30)
    with ozon_act_runtime.worker(task, claim[2]['key']):
        with ozon_act_runtime.checkpoint(wire, 'synthetic', []) as (saved, _):
            assert saved['completed'] == list(range(17))
    assert store.finish(task, claim[1], claim[2], {'items': [{'sku': 7}], 'source_complete': False}, 'paused', 0)
'''


def check(previous, candidate, python):
    with tempfile.TemporaryDirectory(prefix='ozon-quota-rollback-') as tmp:
        for service, phase in ((candidate, 'active'), (previous, 'bridge')):
            subprocess.run([str(python), '-B', '-I', '-c', WORKER, str(Path(service).resolve()), tmp, phase],
                           check=True, timeout=30, stdin=subprocess.DEVNULL)
    print('Ozon quota rollback preserved account cooldown, job and encrypted checkpoint')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--previous', required=True)
    parser.add_argument('--candidate', required=True)
    parser.add_argument('--python', required=True)
    args = parser.parse_args()
    check(args.previous, args.candidate, args.python)


if __name__ == '__main__':
    main()
