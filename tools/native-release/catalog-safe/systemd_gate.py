"""Read-only model of effective-unit checks; not an activation entrypoint.

Callers must verify root-owned unit bytes and credential permissions separately,
hold the deployment lock, and recheck state immediately before activation.
Unknown systemd renderings intentionally fail closed.
"""
import re

SERVICE = '3dprinta-model-catalog-refresh.service'
TIMER = '3dprinta-model-catalog-refresh.timer'
LEGACY = ('3dprinta-model-catalog.service', '3dprinta-model-catalog.timer')
ROOT = '/etc/systemd/system/'
TRIGGER = '/usr/local/libexec/3dprinta-model-catalog-trigger.py'
TOKEN = '/etc/3dprinta-model-catalog/token'

SERVICE_FIELDS = ('LoadState', 'ActiveState', 'SubState', 'UnitFileState', 'FragmentPath', 'DropInPaths',
                  'NeedDaemonReload', 'Type', 'DynamicUser', 'NoNewPrivileges', 'PrivateTmp',
                  'ProtectSystem', 'ProtectHome', 'RestrictAddressFamilies', 'IPAddressAllow',
                  'IPAddressDeny', 'UMask', 'TimeoutStartUSec', 'LoadCredential', 'ExecStart',
                  'ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost', 'PartOf', 'BoundBy',
                  'RequiredBy', 'ConsistsOf', 'PropagatesStopTo', 'TriggeredBy')
TIMER_FIELDS = ('LoadState', 'ActiveState', 'SubState', 'UnitFileState', 'FragmentPath', 'DropInPaths',
                'NeedDaemonReload', 'Unit', 'TimersCalendar', 'Persistent')
UNLOADED_FIELDS = ('LoadState', 'ActiveState', 'FragmentPath')


def _read(read, unit, fields):
    values = read(unit, fields)
    if not isinstance(values, dict) or set(values) != set(fields) or any(not isinstance(x, str) for x in values.values()):
        raise ValueError('Systemd properties unavailable')
    return values


def _no_jobs(jobs, unit):
    if jobs(unit) != '': raise ValueError('Unexpected systemd job')


def absent(read, jobs):
    for unit in (SERVICE, TIMER, *LEGACY):
        _no_jobs(jobs, unit)
        state = _read(read, unit, UNLOADED_FIELDS)
        if state != {'LoadState': 'not-found', 'ActiveState': 'inactive', 'FragmentPath': ''}:
            raise ValueError('Unexpected existing catalog unit')


def preactivation(read, jobs):
    """Require exact expected loaded settings and no queued unit operations."""
    for unit in (SERVICE, TIMER, *LEGACY): _no_jobs(jobs, unit)
    for unit in LEGACY:
        if _read(read, unit, UNLOADED_FIELDS) != {'LoadState': 'not-found', 'ActiveState': 'inactive', 'FragmentPath': ''}:
            raise ValueError('Legacy catalog unit remains')
    service = _read(read, SERVICE, SERVICE_FIELDS)
    expected = {'LoadState': 'loaded', 'ActiveState': 'inactive', 'SubState': 'dead', 'UnitFileState': 'static',
                'FragmentPath': ROOT + SERVICE, 'DropInPaths': '', 'NeedDaemonReload': 'no', 'Type': 'oneshot',
                'DynamicUser': 'yes', 'NoNewPrivileges': 'yes', 'PrivateTmp': 'yes', 'ProtectSystem': 'strict',
                'ProtectHome': 'yes', 'UMask': '0077', 'TimeoutStartUSec': '40s',
                'LoadCredential': 'cf-catalog-token:' + TOKEN}
    if any(service.get(name) != value for name, value in expected.items()):
        raise ValueError('Catalog service settings differ')
    if set(service['RestrictAddressFamilies'].split()) != {'AF_UNIX', 'AF_INET'}:
        raise ValueError('Catalog address families differ')
    if service['IPAddressAllow'].strip() != '127.0.0.1/32' or service['IPAddressDeny'].strip() not in (
            'any', '0.0.0.0/0 ::/0', '::/0 0.0.0.0/0'):
        raise ValueError('Catalog network confinement differs')
    command = ('{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -I -B ' + TRIGGER +
               ' ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }')
    if service['ExecStart'] != command:
        raise ValueError('Catalog trigger differs')
    for name in ('ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost', 'PartOf', 'BoundBy',
                 'RequiredBy', 'ConsistsOf', 'PropagatesStopTo', 'TriggeredBy'):
        # Timer activation creates no dependency until it is enabled.
        if service[name]: raise ValueError('Unexpected catalog hook or dependency')
    timer = _read(read, TIMER, TIMER_FIELDS)
    expected_timer = {'LoadState': 'loaded', 'ActiveState': 'inactive', 'SubState': 'dead', 'UnitFileState': 'disabled',
                      'FragmentPath': ROOT + TIMER, 'DropInPaths': '', 'NeedDaemonReload': 'no', 'Unit': SERVICE,
                      'Persistent': 'yes'}
    if any(timer.get(name) != value for name, value in expected_timer.items()):
        raise ValueError('Catalog timer settings differ')
    calendar = timer['TimersCalendar']
    if (calendar.count('OnCalendar=') != 1 or
            re.fullmatch(r'\{ OnCalendar=\*-\*-\* \*:00,30:00 Europe/Moscow ; next_elapse=[^{}]* \}', calendar) is None):
        raise ValueError('Catalog timer calendar differs')
    for unit in (SERVICE, TIMER, *LEGACY): _no_jobs(jobs, unit)
