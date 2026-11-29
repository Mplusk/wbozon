import gc
import os
import secrets
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from portal import Vault
from content_factory_live_schedule import begin_claim, claim_due, claim_statuses, compare_and_save, finish_claim, latest_claim, provision_claim_credential, read, create_claim_token, authenticate_claim, initialize_from_published_workflow, CLAIM_TOKEN_SLOT


class LiveScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Vault(os.path.join(self.tmp.name, 'vault.db'), secrets.token_bytes(32))

    def tearDown(self):
        gc.collect()
        self.tmp.cleanup()

    def test_store_and_validation(self):
        self.assertIsNone(read(self.vault))
        saved = compare_and_save(self.vault, 0, '10:01', '12:59')
        self.assertEqual(read(self.vault), saved)
        with self.assertRaises(ValueError):
            compare_and_save(self.vault, 0, '10:00', '12:00')
        for bad in ('24:00', '12:60', '8:00', '', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                compare_and_save(self.vault, 1, bad, '12:00')
        self.assertEqual(read(self.vault), saved)

    def test_initialize_only_exact_verified_published_schedule(self):
        scheduled = "={{ (() => { const now = $now.setZone('Europe/Moscow'); const noon = now.set({hour:12,minute:0,second:0,millisecond:0}); return (now < noon ? noon : noon.plus({days:1})).toISO(); })() }}"
        media = "={{ (() => { const now = $now.setZone('Europe/Moscow'); const noon = now.set({hour:12,minute:0,second:0,millisecond:0}); return (now < noon ? noon : noon.plus({days:1})).weekday === 1 ? 'reel' : 'image'; })() }}"
        workflow = {'id': 'zWAbNcKhgzOX2PZq', 'active': True, 'versionId': 'a', 'activeVersionId': 'a', 'settings': {'timezone': 'Europe/Moscow'}, 'nodes': [
            {'name': 'Генерация — 10:00 МСК', 'type': 'n8n-nodes-base.scheduleTrigger', 'parameters': {'rule': {'interval': [{'triggerAtHour': 10}]}}},
            {'name': 'План публикации', 'type': 'n8n-nodes-base.set', 'parameters': {'assignments': {'assignments': [{'name': 'scheduled_at', 'value': scheduled}, {'name': 'media_type', 'value': media}]}}},
        ]}
        workflow['versionId'] = 'other'
        with self.assertRaises(ValueError): initialize_from_published_workflow(self.vault, workflow)
        workflow['versionId'] = 'a'
        self.assertEqual(initialize_from_published_workflow(self.vault, workflow),
                         {'revision': 1, 'generation_time': '10:00', 'publication_time': '12:00'})
        with self.assertRaises(ValueError): initialize_from_published_workflow(self.vault, workflow)

    def test_claim_token_is_distinct_and_never_reissued(self):
        create_claim_token(self.vault)
        token = self.vault.read(CLAIM_TOKEN_SLOT)['token']
        self.assertTrue(authenticate_claim(self.vault, 'Bearer ' + token))
        self.assertFalse(authenticate_claim(self.vault, 'Bearer ' + 'z' * 43))
        with self.assertRaises(ValueError): create_claim_token(self.vault)
        with open(self.vault.path, 'rb') as db:
            self.assertNotIn(token.encode(), db.read())
        with patch('content_factory_n8n_write.bounded_provision', return_value='accepted_unconfirmed') as transport:
            self.assertEqual(provision_claim_credential(self.vault, 'api-key', 'Credential123', 'p'*24), 'accepted_unconfirmed')
            self.assertEqual(transport.call_args.args[0], 'schedule')
            self.assertEqual(transport.call_args.args[3], token)

    def test_concurrent_changes_do_not_overwrite_each_other(self):
        def save(time):
            try:
                return compare_and_save(self.vault, 0, time, '12:00')
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, ('10:00', '11:00')))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(read(self.vault), next(result for result in results if result))

    def test_claim_recovers_before_begin_and_starts_only_once(self):
        compare_and_save(self.vault, 0, '10:01', '12:00')
        due = datetime.fromisoformat('2026-11-30T10:01:30+03:00')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: claim_due(self.vault, '12345', due), range(2)))
        self.assertTrue(all(item['claimed'] for item in results))
        self.assertEqual(results[0]['scheduled_at'], '2026-11-30T12:00:00+03:00')
        self.assertEqual(results[0]['media_type'], 'reel')
        recovered = claim_due(self.vault, '12345', due)
        self.assertTrue(recovered['resumed'])
        compare_and_save(self.vault, 1, '10:00', '13:00')
        self.assertEqual(claim_due(self.vault, '12345', due)['revision'], 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = list(pool.map(lambda _: begin_claim(self.vault, '12345', '2026-11-30', 1, due), range(2)))
        self.assertEqual(sum(item['begun'] for item in starts), 1)
        self.assertEqual(claim_due(self.vault, '12345', due), {'claimed': False})
        self.assertEqual(latest_claim(self.vault, '12345', due)['state'], 'started')
        self.assertEqual(latest_claim(self.vault, '12345', due.replace(hour=11))['state'], 'needs_attention')
        self.assertEqual(finish_claim(self.vault, '12345', '2026-11-30', 1, due), {'finished': True})
        self.assertEqual(finish_claim(self.vault, '12345', '2026-11-30', 1, due), {'finished': True})
        self.assertEqual(latest_claim(self.vault, '12345', due)['state'], 'completed')

    def test_due_crosses_midnight_and_does_not_run_early(self):
        compare_and_save(self.vault, 0, '20:03', '12:00')
        early = datetime.fromisoformat('2026-11-29T20:02:00+03:00')
        due = datetime.fromisoformat('2026-11-29T20:03:00+03:00')
        self.assertEqual(claim_due(self.vault, '12345', early), {'claimed': False})
        result = claim_due(self.vault, '12345', due)
        self.assertEqual(result['scheduled_at'], '2026-11-30T12:00:00+03:00')
        self.assertEqual(result['media_type'], 'reel')

    def test_claim_requires_config_and_aware_time(self):
        with self.assertRaises(ValueError):
            claim_due(self.vault, '12345', datetime.now(timezone.utc))
        with self.assertRaises(ValueError):
            claim_due(self.vault, '12345', datetime(2026, 11, 29))

    def test_no_catchup_and_equal_times_target_next_day(self):
        compare_and_save(self.vault, 0, '12:00', '12:00')
        missed = datetime.fromisoformat('2026-11-29T12:05:00+03:00')
        self.assertEqual(claim_due(self.vault, '12345', missed), {'claimed': False})
        due = datetime.fromisoformat('2026-11-30T12:00:30+03:00')
        result = claim_due(self.vault, '12345', due)
        self.assertEqual(result['scheduled_at'], '2026-12-01T12:00:00+03:00')

    def test_five_minute_tick_crosses_midnight_and_respects_deadline(self):
        compare_and_save(self.vault, 0, '23:58', '12:00')
        tick = datetime.fromisoformat('2026-11-30T00:00:00+03:00')
        result = claim_due(self.vault, '12345', tick)
        self.assertEqual(result['scheduled_at'], '2026-11-30T12:00:00+03:00')
        compare_and_save(self.vault, 1, '10:01', '10:02')
        late = datetime.fromisoformat('2026-12-01T10:05:00+03:00')
        self.assertEqual(claim_due(self.vault, '54321', late), {'claimed': False})
        self.assertEqual(latest_claim(self.vault, '54321', late)['state'], 'missed')

    def test_pending_expires_at_publication_and_cannot_begin(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        due = datetime.fromisoformat('2026-11-29T10:00:01+03:00')
        claim_due(self.vault, '12345', due)
        expired = datetime.fromisoformat('2026-11-29T12:00:01+03:00')
        self.assertEqual(claim_due(self.vault, '12345', expired), {'claimed': False})
        self.assertEqual(begin_claim(self.vault, '12345', '2026-11-29', 1, expired), {'begun': False})
        self.assertEqual(latest_claim(self.vault, '12345', expired)['state'], 'missed')

    def test_older_uncertain_claim_is_visible_after_later_success(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        first = datetime.fromisoformat('2026-11-29T10:00:00+03:00')
        second = datetime.fromisoformat('2026-11-30T10:00:00+03:00')
        claim_due(self.vault, '12345', first)
        begin_claim(self.vault, '12345', '2026-11-29', 1, first)
        claim_due(self.vault, '12345', second)
        begin_claim(self.vault, '12345', '2026-11-30', 1, second)
        finish_claim(self.vault, '12345', '2026-11-30', 1, second)
        result = claim_statuses(self.vault, '12345', second)
        self.assertEqual((result['latest']['local_date'], result['latest']['state']), ('2026-11-30', 'completed'))
        self.assertEqual([(item['local_date'], item['state']) for item in result['unresolved']], [('2026-11-29', 'needs_attention')])

    def test_save_and_claim_read_one_complete_revision(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        due = datetime.fromisoformat('2026-11-29T10:00:00+03:00')
        with ThreadPoolExecutor(max_workers=2) as pool:
            claim = pool.submit(claim_due, self.vault, '12345', due)
            save = pool.submit(compare_and_save, self.vault, 1, '10:00', '13:00')
            result = claim.result()
            save.result()
        self.assertIn((result['revision'], result['scheduled_at']),
                      ((1, '2026-11-29T12:00:00+03:00'), (2, '2026-11-29T13:00:00+03:00')))


if __name__ == '__main__':
    unittest.main()
