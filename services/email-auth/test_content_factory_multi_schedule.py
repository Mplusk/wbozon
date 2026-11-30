import gc
import os
import secrets
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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

    def products(self):
        state = accounts.schedule_state(self.vault, products=True)
        keys = ('instagram_account_id','enabled','generation_time','publication_time','product_key','photo_days','reel_days')
        return state, [{key:row[key] for key in keys} for row in state['accounts']]

    def save_products(self, state, rows, *, confirmed=False):
        return accounts.save_product_schedules(self.vault, state['revision'], state['schedule_revision'], rows,
                                               {accounts.LEGACY_PRODUCT_KEY,'test:item-a','test:item-b'}, rights_confirmed=confirmed)

    def product_tick(self, stamp):
        return schedule.claim_due_multi(self.vault, stamp, products=True)

    def test_product_migration_legacy_pending_claim_and_incompatible_client(self):
        rows = self.rows()
        rows[0].update(days=[1,4])
        self.save(rows)
        old = self.tick(self.monday)
        state, rules = self.products()
        self.assertEqual((rules[0]['product_key'],rules[0]['reel_days'],rules[0]['photo_days']),
                         (accounts.LEGACY_PRODUCT_KEY,[1],[4]))
        self.assertFalse(accounts.products_configured(self.vault))
        rules[0].update(product_key='test:item-a',photo_days=[1],reel_days=[4])
        self.save_products(state,rules,confirmed=True)
        self.assertTrue(accounts.products_configured(self.vault))
        with self.assertRaises(accounts.AccountConflict):
            self.tick(self.monday)
        with self.assertRaises(accounts.AccountConflict):
            accounts.save_schedules(self.vault,state['revision'],state['schedule_revision'],rows)
        resumed = self.product_tick(self.monday + timedelta(minutes=1))
        self.assertEqual((resumed['product_key'], resumed['media_type'], resumed['revision']),
                         (accounts.LEGACY_PRODUCT_KEY,old['media_type'],old['revision']))

    def test_products_and_formats_reserved_per_account_before_edits_and_restart(self):
        stamp = self.monday - timedelta(minutes=601)  # Sunday 23:59 in Moscow
        state, rows = self.products()
        for row in rows: row.update(generation_time='23:59',publication_time='00:07',enabled=True)
        rows[0].update(product_key='test:item-a',photo_days=[1],reel_days=[4])
        rows[1].update(product_key='test:item-b',photo_days=[4],reel_days=[1])
        self.save_products(state,rows,confirmed=True)
        first = self.product_tick(stamp)
        state, rows = self.products()
        for row in rows: row.update(product_key=accounts.LEGACY_PRODUCT_KEY,enabled=False,photo_days=[],reel_days=[])
        self.save_products(state,rows)
        accounts.remove(self.vault,self.B,state['revision'])
        second = self.product_tick(stamp + timedelta(minutes=1))
        self.assertEqual({job['instagram_account_id']:(job['product_key'],job['media_type'],job['scheduled_at'])
                          for job in (first,second)},
                         {self.A:('test:item-a','image','2026-11-30T00:07:00+03:00'),
                          self.B:('test:item-b','reel','2026-11-30T00:07:00+03:00')})
        self.assertEqual(first['revision'],second['revision'])
        self.assertTrue(schedule.skip_claim(self.vault,*self.binding(first),stamp)['skipped'])
        self.assertTrue(schedule.skip_claim(self.vault,*self.binding(second),stamp)['skipped'])
        self.assertFalse(self.product_tick(stamp+timedelta(days=7))['claimed'])

    def test_product_manual_preview_uses_future_publication_weekday_and_paused_profile(self):
        state, rows = self.products()
        rows[1].update(product_key='test:item-b',publication_time='10:00',photo_days=[3],reel_days=[1])
        self.save_products(state,rows,confirmed=True)
        accounts.select_manual(self.vault,self.B,state['revision'])
        before = accounts.manual_product(self.vault,self.monday - timedelta(seconds=1))
        self.assertEqual(before, {'instagram_account_id':self.B,'product_key':'test:item-b',
                                  'manual_plan':{'scheduled_at':'2026-11-30T10:00:00+03:00','media_type':'reel'}})
        later = accounts.manual_product(self.vault,self.monday)
        self.assertEqual(later['manual_plan'],{'scheduled_at':'2026-12-02T10:00:00+03:00','media_type':'image'})
        state, rows = self.products()
        rows[1].update(photo_days=[],reel_days=[])
        self.save_products(state,rows)
        self.assertIsNone(accounts.manual_product(self.vault,self.monday)['manual_plan'])

    def test_product_changes_require_approved_catalog_rights_and_valid_week(self):
        state, rows = self.products()
        for change in (dict(photo_days=[1],reel_days=[1]),dict(reel_days=[True]),dict(photo_days=[0]),
                       dict(photo_days='2'),dict(product_key={'bad':True}),dict(product_key='test:unknown'),
                       dict(enabled=True,photo_days=[],reel_days=[])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.save_products(state,[dict(rows[0],**change),rows[1]],confirmed=True)
        for row in rows: row['product_key'] = 'test:item-b'
        with self.assertRaises(ValueError):
            self.save_products(state,rows)
        self.assertFalse(accounts.products_configured(self.vault))
        self.save_products(state,rows,confirmed=True)
        with self.assertRaises(accounts.AccountConflict):
            self.save_products(state,rows,confirmed=True)
        current, rules = self.products()
        rules[0].update(photo_days=[2,3])
        self.save_products(current,rules)
        with closing(sqlite3.connect(self.vault.path)) as db:
            self.assertEqual(dict(db.execute('SELECT account_id,product_key FROM cf_product_rights_audit')),
                             {self.A:'test:item-b',self.B:'test:item-b'})

    def test_retired_product_can_be_paused_and_cannot_be_reenabled(self):
        state, rows = self.products()
        rows[0]['product_key'] = 'test:item-a'
        self.save_products(state,rows,confirmed=True)
        state, rows = self.products()
        rows[0]['enabled'] = False
        retired = accounts.save_product_schedules(self.vault,state['revision'],state['schedule_revision'],rows,())
        self.assertFalse(retired['accounts'][0]['enabled'])
        rows[0]['enabled'] = True
        with self.assertRaises(ValueError):
            accounts.save_product_schedules(self.vault,retired['revision'],retired['schedule_revision'],rows,())
