import gc
import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import content_factory_accounts as accounts
import content_factory_live_schedule as schedule
from portal import Vault


class MultiScheduleTests(unittest.TestCase):
    A = accounts.LEGACY_ACCOUNT_ID
    B = '1784140000000000123456789'
    monday = datetime.fromisoformat('2026-11-30T10:00:00+03:00')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(gc.collect)
        self.vault = Vault(os.path.join(temp.name, 'vault.db'), secrets.token_bytes(32))
        schedule.compare_and_save(self.vault, 0, '10:00', '12:00')
        accounts.add(self.vault, self.B, 0)
        lease = accounts.challenge(self.vault)
        accounts.complete(self.vault, self.B, lease['nonce'], 'verified', 'other.profile')

    def state(self):
        return accounts.schedule_state(self.vault)

    def rows(self):
        keys = ('instagram_account_id','enabled','days','publication_time','generation_time')
        return [{k:row[k] for k in keys} for row in self.state()['accounts']]

    def save(self, rows):
        state = self.state()
        return accounts.save_schedules(self.vault, state['revision'], state['schedule_revision'], rows)

    def both(self):
        rows = self.rows()
        rows[1]['enabled'] = True
        return self.save(rows)

    def tick(self, now):
        return schedule.claim_due_multi(self.vault, now)

    @staticmethod
    def binding(job):
        return job['instagram_account_id'], job['local_date'], job['revision']

    def test_upgrade_stale_edit_and_pause(self):
        initial = self.state()
        self.assertEqual([a['enabled'] for a in initial['accounts']], [True,False])
        self.assertEqual(initial['accounts'][0]['days'], list(range(1,8)))
        saved = self.both()
        with self.assertRaises(accounts.AccountConflict):
            accounts.save_schedules(self.vault, initial['revision'],initial['schedule_revision'],self.rows())
        self.assertEqual(saved,self.state())
        for method in (lambda: schedule.compare_and_save(self.vault,1,'14:00','15:00'),
                       lambda: schedule.claim_due(self.vault,self.A,self.monday,registry=True,account_aware=True)):
            with self.assertRaises(accounts.AccountConflict): method()
        for row in self.rows():
            self.assertTrue(row['enabled'])
        with self.assertRaises(ValueError): accounts.remove(self.vault,self.B,saved['revision'])
        rows = self.rows()
        for row in rows: row.update(enabled=False, days=[])
        self.save(rows)
        self.assertFalse(self.tick(self.monday)['claimed'])
        accounts.remove(self.vault,self.B,self.state()['revision'])
        self.assertEqual(len(self.state()['accounts']),1)

    def test_manual_change_preserves_existing_schedule_and_account_eligibility(self):
        accounts.select_manual(self.vault,self.B,self.state()['revision'])
        state = self.state()
        self.assertEqual(state['selected_account_id'],self.B)
        self.assertEqual([a['enabled'] for a in state['accounts']], [True,False])
        self.assertEqual(self.tick(self.monday)['instagram_account_id'],self.A)
        rows = self.rows()
        for invalid in ([rows[0]], [rows[1],rows[1]], [rows[0],dict(rows[1],days=[True])],
                        [rows[0],dict(rows[1],enabled=True,days=[])], [rows[0],dict(rows[1],days=[2,2])],
                        [rows[0],dict(rows[1],generation_time='12:90')]):
            with self.assertRaises(ValueError): self.save(invalid)

    def test_overnight_days_follow_publication_and_two_profiles_keep_own_time(self):
        rows = self.rows()
        rows[0].update(generation_time='23:58',publication_time='00:01',days=[1])
        rows[1].update(enabled=True,generation_time='10:01',publication_time='10:02',days=[2])
        self.save(rows)
        sunday = self.monday.replace(day=29,hour=23,minute=58)
        a = self.tick(sunday)
        self.assertEqual((a['instagram_account_id'],a['scheduled_at'],a['media_type']),
                         (self.A,'2026-11-30T00:01:00+03:00','reel'))
        schedule.skip_claim(self.vault,*self.binding(a),sunday)
        self.assertFalse(self.tick(self.monday.replace(minute=1))['claimed'])
        self.assertFalse(self.tick(sunday + timedelta(days=1))['claimed'])
        b = self.tick(self.monday.replace(minute=1) + timedelta(days=1))
        self.assertEqual((b['instagram_account_id'],b['scheduled_at'],b['media_type']),
                         (self.B,'2026-12-01T10:02:00+03:00','image'))

    def test_all_due_jobs_survive_next_tick_edit_restart_and_publication_deadline(self):
        rows = self.rows()
        for row in rows: row.update(enabled=True,publication_time='10:01',days=[1])
        self.save(rows)
        now = self.monday
        first = self.tick(now)
        rows = self.rows()
        for row in rows: row.update(enabled=False,publication_time='14:00')
        self.save(rows)
        second = self.tick(now+timedelta(minutes=1))
        self.assertNotEqual(first['instagram_account_id'],second['instagram_account_id'])
        self.assertEqual(first['scheduled_at'],second['scheduled_at'])
        late = now + timedelta(minutes=4)
        for i,job in enumerate((second,first),1):
            args = (self.vault,str(i),*self.binding(job),late)
            self.assertFalse(schedule.begin_claim(self.vault,*self.binding(job),now)['begun'])
            self.assertTrue(schedule.acquire_budget(*args)['granted'])
            self.assertTrue(schedule.begin_budget(*args)['begun'])
            self.assertFalse(schedule.begin_budget(*args)['begun'])
            self.assertTrue(schedule.release_budget(*args,outcome='reserved')['released'])
            self.assertTrue(schedule.release_budget(*args,outcome='reserved')['released'])
        self.assertFalse(self.tick(late)['claimed'])
        self.assertFalse(self.tick(now+timedelta(days=7))['claimed'])

    def test_read_lease_expires_and_unknown_writes_block_other_budget_readers(self):
        self.both()
        now = self.monday
        with ThreadPoolExecutor(2) as workers:
            first, second = workers.map(self.tick,[now,now])
        self.assertEqual({first['instagram_account_id'],second['instagram_account_id']},{self.A,self.B})
        a = (self.vault,'1',*self.binding(first))
        manual = (self.vault,'2',self.B,None,None)
        self.assertTrue(schedule.acquire_budget(*a,now)['granted'])
        self.assertFalse(schedule.acquire_budget(*manual,now)['granted'])
        later = now + timedelta(seconds=120)
        self.assertTrue(schedule.acquire_budget(*manual,later)['granted'])
        self.assertFalse(schedule.begin_budget(*a,later)['begun'])
        self.assertTrue(schedule.begin_budget(*manual,later)['begun'])
        self.assertIsNone(schedule.claim_statuses_all(self.vault,later)['budget_reconciliation'])
        wrong = (self.vault,'2',*self.binding(second))
        self.assertFalse(schedule.release_budget(*wrong,later,outcome='reserved')['released'])
        later += timedelta(minutes=10)
        held = schedule.claim_statuses_all(self.vault,later)['budget_reconciliation']
        self.assertEqual((held['execution_id'],held['instagram_account_id'],held['local_date'],held['revision']),
                         ('2',self.B,None,None))
        b = (self.vault,'3',*self.binding(second))
        self.assertFalse(schedule.acquire_budget(*b,later)['granted'])
        self.assertTrue(schedule.release_budget(*manual,later,outcome='reserved')['released'])
        self.assertIsNone(schedule.claim_statuses_all(self.vault,later)['budget_reconciliation'])
        self.assertTrue(schedule.acquire_budget(*b,later)['granted'])
        self.assertTrue(schedule.release_budget(*b,later,outcome='denied')['released'])
        self.assertEqual(schedule.latest_claim(self.vault,second['instagram_account_id'],later)['state'],'budget_denied')
        self.assertFalse(schedule.begin_budget(*b,later)['begun'])

    def test_legacy_resume_and_new_reservation_statuses_after_deadline(self):
        now = self.monday
        old = schedule.claim_due(self.vault,self.A,now,registry=True,account_aware=True)
        self.both()
        self.tick(now)
        states = schedule.claim_statuses_all(self.vault,now+timedelta(hours=3))
        states = [states['latest'],*states['unresolved']]
        self.assertIn((self.A,'missed'), [(s['instagram_account_id'],s['state']) for s in states])
        self.assertEqual(schedule.latest_claim(self.vault,self.B,now+timedelta(hours=3))['state'],'claimed')
        new = self.tick(now+timedelta(hours=3))
        self.assertEqual(new['instagram_account_id'],self.B)
        self.assertFalse(self.tick(now+timedelta(hours=26))['claimed'])
        self.assertFalse(schedule.begin_claim(self.vault,*self.binding(old),now+timedelta(hours=3))['begun'])
