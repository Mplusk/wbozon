"""Checks for local systemd and an independent external runner, without credentials."""
import argparse
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import time


EDGE_EVENT = re.compile(
    rb'event=portal_edge request_id=[a-f0-9]{32} profile="(?P<profile>web|login|api|mcp|save|file|catalog|search|)" '
    rb'status=(?P<status>[1-5][0-9]{2}) matched=(?P<matched>true|false) rule=(?P<rule>[0-9]{1,10}) '
    rb'failure=(?P<failure>true|false)(?: country=(?P<country>[A-Z]{2}) decision=(?P<decision>[a-z]+) '
    rb'mode=(?P<mode>observe|block)(?: geo_db=(?P<geo_db>ready|missing|disabled))?)? ms=(?P<ms>[0-9]{1,9})$')


def event_summary(stream):
    """Consume one bounded journal interval. Never print raw or unrecognised data."""
    counts, latencies, alerts = {}, {}, set()
    for i in range(50001):
        line = stream.readline(2048)
        if not line:
            break
        if i == 50000 or len(line) == 2048:
            alerts.add('event_overflow')
            break
        match = EDGE_EVENT.search(line.rstrip())
        if not match:
            continue
        group, code, matched, failure, ms = (match.group(k) for k in ("profile", "status", "matched", "failure", "ms"))
        name = group.decode('ascii') or 'unknown'
        row = counts.setdefault(name, dict(total=0, denied=0, limited=0, errors=0, matched=0))
        row['total'] += 1
        row['denied'] += code in (b'401', b'403')
        row['limited'] += code == b'429'
        row['errors'] += code.startswith(b'5')
        row['matched'] += matched == b'true'
        latencies.setdefault(name, []).append(int(ms))
        if failure == b'true':
            alerts.add('inspection_failed')
    if not counts:
        alerts.add('no_edge_events')
    for name, row in counts.items():
        row['p95_ms'] = sorted(latencies[name])[(row['total'] * 95 - 1) // 100]
        for field, threshold in (('errors', 3), ('denied', 20), ('limited', 10), ('matched', 8)):
            if row[field] >= threshold:
                alerts.add(name + '_' + field)
    return dict(event='portal_window', profiles=counts, alerts=sorted(alerts))


def backup_ok(report, now):
    if not isinstance(report, dict) or report.get('state') != 'uploaded_and_verified':
        return False
    try:
        stamp = datetime.fromisoformat(report['last_success'])
        return 0 <= (now - stamp).total_seconds() <= 30*3600
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


def public():
    conn=http.client.HTTPSConnection('3dprinta.shop', timeout=8, context=ssl.create_default_context())
    try:
        conn.connect()
        remaining=ssl.cert_time_to_seconds(conn.sock.getpeercert()['notAfter'])-time.time()
        if remaining < 14*86400:
            yield 'certificate_expiring'
        conn.request('GET','/healthz',headers={'Accept':'application/json','User-Agent':'3DPRINTA availability'})
        response=conn.getresponse()
        if response.status != 200 or json.loads(response.read(1024)) != {'status':'ok'}:
            yield 'health_failed'
    except (OSError,ValueError,KeyError,http.client.HTTPException):
        yield 'tls_or_health_failed'
    finally:
        conn.close()


def local():
    total,_,free=shutil.disk_usage('/var/lib')
    if free < max(total*.15, 2*1024**3):
        yield 'disk_low'
    if Path('/run/reboot-required').exists():
        yield 'reboot_pending'
    try:
        report=json.loads(Path('/var/lib/wbozon-yandex-backup/status.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        report=None
    if not backup_ok(report,datetime.now(timezone.utc)):
        yield 'backup_stale_or_failed'
    for name in ('3dprinta-portal.service','portal-edge.service','wbozon-yandex-backup.timer',
                 'wbozon-cost-sync.timer','wbozon-market-archive.timer'):
        if subprocess.run(['systemctl','is-active','--quiet',name],timeout=5).returncode:
            yield 'inactive_'+name
    if subprocess.check_output(['timedatectl','show','-p','NTPSynchronized','--value'],timeout=5).strip()!=b'yes':
        yield 'clock_unconfirmed'


def main():
    parser=argparse.ArgumentParser()
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--local',action='store_true')
    modes.add_argument('--events',action='store_true')
    args=parser.parse_args()
    if args.events:
        summary=event_summary(sys.stdin.buffer)
        print(json.dumps(summary,separators=(',',':')))
        return int(bool(summary['alerts']))
    try:
        alerts=list(local() if args.local else public())
    except (OSError,subprocess.SubprocessError):
        alerts=['monitor_error']
    print(json.dumps({'event':'portal_watch','alerts':alerts},separators=(',',':')))
    return int(bool(alerts))


if __name__=='__main__':
    sys.exit(main())
