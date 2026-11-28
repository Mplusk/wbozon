"""Read-only model of effective-unit checks; not an activation entrypoint.

Callers must verify root-owned unit bytes and credential permissions separately,
hold the deployment lock, and recheck state immediately before activation.
Unknown systemd renderings intentionally fail closed.
"""
import re
import subprocess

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


def _systemctl(args):
    result = subprocess.run(['/usr/bin/systemctl', *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, timeout=20, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'})
    if result.returncode or len(result.stdout) > 65536:
        raise ValueError('Systemd query unavailable')
    return result.stdout


def systemd_jobs(unit):
    if unit not in (SERVICE, TIMER, *LEGACY): raise ValueError('Unexpected catalog unit')
    return _systemctl(['list-jobs', '--no-legend', '--no-pager', unit]).strip()


def systemd_read(unit, fields):
    if (unit not in (SERVICE, TIMER, *LEGACY) or not isinstance(fields, tuple) or
            any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*', name) for name in fields)):
        raise ValueError('Unexpected systemd query')
    raw = _systemctl(['show', '--all', unit, '--property=' + ','.join(fields)])
    result = {}
    for line in raw.splitlines():
        if '=' in line:
            name, value = line.split('=', 1)
            if name in fields:
                if name in result: raise ValueError('Duplicate systemd property')
                result[name] = value
    hooks = ('ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost')
    if unit == SERVICE and (('LoadCredential' in fields and result.get('LoadCredential') == '[unprintable]') or
                            any(name in fields and name not in result for name in hooks)):
        # Keep the connection and unit reference alive during the D-Bus query;
        # otherwise systemd may garbage-collect an inactive unit in between.
        import dbus
        bus = dbus.SystemBus()
        manager = dbus.Interface(bus.get_object('org.freedesktop.systemd1', '/org/freedesktop/systemd1'),
                                 'org.freedesktop.systemd1.Manager')
        unit_path = str(manager.LoadUnit(unit))
        if not unit_path.startswith('/org/freedesktop/systemd1/unit/'):
            raise ValueError('Systemd unit object unavailable')
        manager.RefUnit(unit)
        try:
            properties = dbus.Interface(bus.get_object('org.freedesktop.systemd1', unit_path),
                                        'org.freedesktop.DBus.Properties')
            if 'LoadCredential' in fields:
                credential = [(str(item[0]), str(item[1])) for item in
                              properties.Get('org.freedesktop.systemd1.Service', 'LoadCredential')]
                if len(credential) != 1: raise ValueError('Systemd credential mapping differs')
                result['LoadCredential'] = credential[0][0] + ':' + credential[0][1]
            for name in hooks:
                if name in fields and name not in result:
                    value = properties.Get('org.freedesktop.systemd1.Service', name)
                    result[name] = '' if len(value) == 0 else 'configured'
        finally:
            manager.UnrefUnit(unit)
    return result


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


def preactivation(read, jobs, *, reconcile=False):
    """Check loaded settings and return the stable, observed timer state."""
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
    ran_once = (reconcile and re.fullmatch(
        re.escape(command.split(' ; start_time=')[0]) +
        r' ; start_time=[^;{}]+ ; stop_time=[^;{}]+ ; pid=[0-9]+ ; code=[a-z()]+ ; status=[0-9]+/[A-Za-z0-9]+ \}',
        service['ExecStart']))
    if service['ExecStart'] != command and not ran_once:
        raise ValueError('Catalog trigger differs')
    for name in ('ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost', 'PartOf', 'BoundBy',
                 'RequiredBy', 'ConsistsOf', 'PropagatesStopTo'):
        if service[name]: raise ValueError('Unexpected catalog hook or dependency')
    if service['TriggeredBy'] not in ('', TIMER): raise ValueError('Unexpected catalog trigger')
    timer = _read(read, TIMER, TIMER_FIELDS)
    expected_timer = {'LoadState': 'loaded',
                      'FragmentPath': ROOT + TIMER, 'DropInPaths': '', 'NeedDaemonReload': 'no', 'Unit': SERVICE,
                      'Persistent': 'yes'}
    if any(timer.get(name) != value for name, value in expected_timer.items()):
        raise ValueError('Catalog timer settings differ')
    state = (timer['UnitFileState'], timer['ActiveState'], timer['SubState'])
    allowed = {('disabled', 'inactive', 'dead')}
    if reconcile:
        allowed.update({('enabled', 'inactive', 'dead'), ('enabled', 'active', 'waiting')})
    if state not in allowed:
        raise ValueError('Unexpected catalog timer state')
    calendar = timer['TimersCalendar']
    if (calendar.count('OnCalendar=') != 1 or
            re.fullmatch(r'\{ OnCalendar=\*-\*-\* \*:00,30:00 Europe/Moscow ; next_elapse=[^{}]* \}', calendar) is None):
        raise ValueError('Catalog timer calendar differs')
    # Reading the timer may cause systemd to load its referenced service.
    # Re-read both units; permit only the expected timer as a new trigger.
    again = _read(read, SERVICE, SERVICE_FIELDS)
    if (again['TriggeredBy'] not in ('', TIMER) or
            any(again[name] != service[name] for name in SERVICE_FIELDS if name != 'TriggeredBy') or
            _read(read, TIMER, TIMER_FIELDS) != timer):
        raise ValueError('Catalog unit changed during preflight')
    for unit in (SERVICE, TIMER, *LEGACY): _no_jobs(jobs, unit)
    return state
