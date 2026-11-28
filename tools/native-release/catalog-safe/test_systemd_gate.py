"""Checks for a synthetic systemd response; no system services are touched."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import systemd_gate as gate


class SystemdGateTests(unittest.TestCase):
    def setUp(self):
        absent = {'LoadState': 'not-found', 'ActiveState': 'inactive', 'FragmentPath': ''}
        service = {name: '' for name in gate.SERVICE_FIELDS}
        service.update(LoadState='loaded', ActiveState='inactive', SubState='dead', UnitFileState='static',
                       FragmentPath=gate.ROOT + gate.SERVICE, DropInPaths='', NeedDaemonReload='no',
                       Type='oneshot', DynamicUser='yes', NoNewPrivileges='yes', PrivateTmp='yes',
                       ProtectSystem='strict', ProtectHome='yes', RestrictAddressFamilies='AF_UNIX AF_INET',
                       IPAddressAllow='127.0.0.1/32', IPAddressDeny='0.0.0.0/0 ::/0', UMask='0077',
                       TimeoutStartUSec='40s', LoadCredential='cf-catalog-token:' + gate.TOKEN,
                       ExecStart=('{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -I -B ' + gate.TRIGGER +
                                  ' ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }'))
        timer = {name: '' for name in gate.TIMER_FIELDS}
        timer.update(LoadState='loaded', ActiveState='inactive', SubState='dead', UnitFileState='disabled',
                     FragmentPath=gate.ROOT + gate.TIMER, DropInPaths='', NeedDaemonReload='no', Unit=gate.SERVICE,
                     TimersCalendar='{ OnCalendar=*-*-* *:00,30:00 Europe/Moscow ; next_elapse=n/a }', Persistent='yes')
        self.loaded = {gate.SERVICE: service, gate.TIMER: timer, **{name: dict(absent) for name in gate.LEGACY}}
        self.unloaded = {name: dict(absent) for name in (gate.SERVICE, gate.TIMER, *gate.LEGACY)}

    def reader(self, values):
        return lambda name, fields: {field: values[name][field] for field in fields}

    @staticmethod
    def no_jobs(_name): return ''

    def test_expected_states_are_accepted(self):
        gate.absent(self.reader(self.unloaded), self.no_jobs)
        gate.preactivation(self.reader(self.loaded), self.no_jobs)

    def test_existing_legacy_or_busy_unit_is_refused(self):
        self.unloaded[gate.LEGACY[0]]['LoadState'] = 'loaded'
        with self.assertRaises(ValueError): gate.absent(self.reader(self.unloaded), self.no_jobs)
        with self.assertRaises(ValueError): gate.preactivation(self.reader(self.loaded), lambda _: 'queued job')

    def test_changed_security_settings_and_dropins_are_refused(self):
        for name, changed in (('DynamicUser', 'no'), ('ProtectSystem', 'no'),
                              ('IPAddressAllow', '0.0.0.0/0'), ('DropInPaths', '/unexpected.conf'),
                              ('LoadCredential', 'different:/secret')):
            original = self.loaded[gate.SERVICE][name]
            self.loaded[gate.SERVICE][name] = changed
            with self.subTest(property=name), self.assertRaises(ValueError):
                gate.preactivation(self.reader(self.loaded), self.no_jobs)
            self.loaded[gate.SERVICE][name] = original

    def test_changed_trigger_calendar_or_reload_is_refused(self):
        self.loaded[gate.SERVICE]['ExecStart'] += ' extra'
        with self.assertRaises(ValueError): gate.preactivation(self.reader(self.loaded), self.no_jobs)
        self.setUp()
        self.loaded[gate.TIMER]['TimersCalendar'] = '{ OnCalendar=*-*-* 03:00:00 UTC ; next_elapse=n/a }'
        with self.assertRaises(ValueError): gate.preactivation(self.reader(self.loaded), self.no_jobs)
        self.setUp()
        self.loaded[gate.TIMER]['NeedDaemonReload'] = 'yes'
        with self.assertRaises(ValueError): gate.preactivation(self.reader(self.loaded), self.no_jobs)

    def test_systemd_command_failure_never_means_no_jobs(self):
        with patch.object(gate.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='')):
            with self.assertRaises(ValueError): gate.systemd_jobs(gate.SERVICE)

    def test_unexpected_trigger_added_during_inspection_is_refused(self):
        count = [0]
        def read(name, fields):
            result = self.reader(self.loaded)(name, fields)
            if name == gate.SERVICE:
                count[0] += 1
                if count[0] == 2: result['TriggeredBy'] = 'unexpected.timer'
            return result
        with self.assertRaises(ValueError): gate.preactivation(read, self.no_jobs)


if __name__ == '__main__': unittest.main()
