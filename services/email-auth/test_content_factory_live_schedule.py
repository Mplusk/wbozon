import gc
import os
import secrets
import tempfile
import unittest
import sys
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from portal import Vault
from content_factory_live_schedule import activation, activate_runtime, activate_edit_for_reviewed_graph, begin_claim, claim_due, claim_statuses, compare_and_save, finish_claim, latest_claim, provision_claim_credential, read, create_claim_token, authenticate_claim, initialize_from_published_workflow, restore_blocked, CLAIM_TOKEN_SLOT
from content_factory_live_schedule import skip_claim


class LiveScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.key = secrets.token_bytes(32)
        self.vault = Vault(os.path.join(self.tmp.name, 'vault.db'), self.key)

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

    def test_publication_must_follow_first_nominal_check(self):
        saved = compare_and_save(self.vault, 0, '10:00', '12:00')
        for generation, publication in (('10:01', '10:02'), ('10:01', '10:05'),
                                        ('10:04', '10:05'), ('23:59', '00:00')):
            with self.subTest(generation=generation, publication=publication):
                with self.assertRaisesRegex(ValueError, 'first scheduler check'):
                    compare_and_save(self.vault, 1, generation, publication)
                self.assertEqual(read(self.vault), saved)
        for generation, publication in (('10:01', '10:06'), ('10:00', '10:01'),
                                        ('10:01', '10:01'), ('20:00', '12:00'),
                                        ('23:59', '00:01')):
            with self.subTest(generation=generation, publication=publication):
                saved = compare_and_save(self.vault, saved['revision'], generation, publication)
        saved = compare_and_save(self.vault, saved['revision'], '10:01', '10:06')
        result = claim_due(self.vault, '123', datetime(2026, 11, 29, 7, 5, tzinfo=timezone.utc))
        self.assertTrue(result['claimed'])
        self.assertEqual(result['revision'], saved['revision'])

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

    def test_activation_requires_complete_bootstrap_and_reviewed_graph(self):
        import hashlib, json
        self.assertIsNone(activation(self.vault))
        with self.assertRaises(ValueError): activate_runtime(self.vault)
        compare_and_save(self.vault, 0, '10:00', '12:00')
        create_claim_token(self.vault)
        activate_runtime(self.vault)
        self.assertEqual(activation(self.vault), {'runtime': True, 'edit_version': None})
        version = '12345678-1234-1234-1234-123456789abc'
        cron = {'rule': {'interval': [{'field': 'cronExpression', 'expression': '*/5 * * * *'}]}}
        nodes = [{'name': name, 'type': 'n8n-nodes-base.scheduleTrigger', 'parameters': cron} for name in
                 ('Генерация — проверка каждые 5 минут', 'Публикация — проверка каждые 5 минут')]
        nodes.append({'name': 'Генерация — 10:00 МСК', 'type': 'n8n-nodes-base.scheduleTrigger', 'disabled': True})
        for name, suffix in (('Получить задачу по расписанию', 'claim'),
                             ('Подтвердить запуск по расписанию', 'begin'),
                             ('Отметить успешную постановку в очередь', 'finish'),
                             ('Отметить занятую дату', 'skip')):
            nodes.append({'name': name, 'type': 'n8n-nodes-base.httpRequest',
                          'parameters': {'method': 'POST', 'url': 'https://3dprinta.shop/api/content-factory/schedule/' + suffix},
                          'credentials': {'httpTemplatedCustomAuth': {'id':'cfSchedClaimV01', 'name':'SIDZEN CF Schedule Claim'}}})
        nodes[-1]['parameters'].update({'authentication': 'genericCredentialType', 'genericAuthType': 'httpTemplatedCustomAuth',
            'sendBody': True, 'contentType': 'json', 'specifyBody': 'json',
            'options': {'timeout': 10000, 'redirect': {'redirect': {'followRedirects': False}}},
            'jsonBody': "={{ JSON.stringify({local_date:$('Получить задачу по расписанию').first().json.local_date,revision:$('Получить задачу по расписанию').first().json.revision}) }}"})
        day = "DateTime.fromISO($('План публикации').first().json.scheduled_at, {setZone: true}).setZone('Europe/Moscow').startOf('day')"
        nodes.append({'name': 'Проверить дату в очереди', 'type': 'n8n-nodes-base.dataTable', 'alwaysOutputData': True,
            'parameters': {'resource': 'row', 'operation': 'get', 'dataTableId': {'value': 'IeU0DQdy1Qq33yxz'},
                'matchType': 'allConditions', 'returnAll': False, 'limit': 1, 'filters': {'conditions': [
                    {'keyName': 'instagram_account_id', 'condition': 'eq', 'keyValue': '17841424373107722'},
                    {'keyName': 'scheduled_at', 'condition': 'gte', 'keyValue': '={{ ' + day + '.toUTC().toISO() }}'},
                    {'keyName': 'scheduled_at', 'condition': 'lt', 'keyValue': '={{ ' + day + '.plus({days: 1}).toUTC().toISO() }}'}]}}})
        for name, expression in (('Дата свободна?', '={{ !$json.id }}'),
                                 ('Занятая дата по расписанию?', "={{ $('Получить задачу по расписанию').isExecuted }}")):
            nodes.append({'name': name, 'type': 'n8n-nodes-base.if', 'parameters': {'conditions': {'combinator': 'and',
                'conditions': [{'leftValue': expression, 'rightValue': True, 'operator': {'type': 'boolean', 'operation': 'equals'}}]}}})
        pairs = [('План публикации', 0, 'Проверить дату в очереди'),
                 ('Проверить дату в очереди', 0, 'Дата свободна?'),
                 ('Дата свободна?', 0, 'Настройки бюджета'),
                 ('Дата свободна?', 1, 'Занятая дата по расписанию?'),
                 ('Занятая дата по расписанию?', 0, 'Отметить занятую дату'),
                 ('Генерация — проверка каждые 5 минут', 0, 'Получить задачу по расписанию'),
                 ('Получить задачу по расписанию', 0, 'Наступило время генерации?'),
                 ('Наступило время генерации?', 0, 'Модели из кабинета'),
                 ('Бюджет позволяет?', 0, 'Запуск по расписанию?'),
                 ('Запуск по расписанию?', 0, 'Подтвердить запуск по расписанию'),
                 ('Запуск по расписанию?', 1, 'Зарезервировать расход'),
                 ('Подтвердить запуск по расписанию', 0, 'Запуск получен?'),
                 ('Запуск получен?', 0, 'Зарезервировать расход'),
                 ('Идея в очереди — изображение', 0, 'Завершить запланированный запуск?'),
                 ('Идея в очереди — видео', 0, 'Завершить запланированный запуск?'),
                 ('Завершить запланированный запуск?', 0, 'Отметить успешную постановку в очередь'),
                 ('Публикация — проверка каждые 5 минут', 0, 'Instagram — подготовить'),
                 ('Instagram — подготовить', 0, 'Instagram — проверить и опубликовать')]
        connections = {}
        for source, index, target in pairs:
            main = connections.setdefault(source, {'main': []})['main']
            while len(main) <= index: main.append([])
            main[index].append({'node': target, 'type': 'main', 'index': 0})
        graph = {'nodes': nodes, 'connections': connections, 'settings': {'timezone': 'Europe/Moscow', 'executionOrder': 'v1'}}
        workflow = {'id': 'zWAbNcKhgzOX2PZq', 'active': True, 'versionId': version, 'activeVersionId': version, **graph}
        digest = hashlib.sha256(json.dumps(graph, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')).hexdigest()
        with self.assertRaises(ValueError): activate_edit_for_reviewed_graph(self.vault, workflow, '0'*64)
        self.assertIsNone(activation(self.vault)['edit_version'])
        import copy
        broken = copy.deepcopy(workflow)
        broken['connections']['Дата свободна?']['main'][1] = [{'node': 'Настройки бюджета', 'type': 'main', 'index': 0}]
        broken_graph = {k: broken[k] for k in ('nodes', 'connections', 'settings')}
        broken_digest = hashlib.sha256(json.dumps(broken_graph, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')).hexdigest()
        with self.assertRaises(ValueError): activate_edit_for_reviewed_graph(self.vault, broken, broken_digest)
        self.assertIsNone(activation(self.vault)['edit_version'])
        for mutation in ('account', 'range', 'always_output', 'skip_body'):
            with self.subTest(mutation=mutation):
                broken = copy.deepcopy(workflow)
                guard = next(node for node in broken['nodes'] if node['name'] == 'Проверить дату в очереди')
                if mutation == 'account': guard['parameters']['filters']['conditions'][0]['keyValue'] = '999'
                elif mutation == 'range': guard['parameters']['filters']['conditions'][1]['condition'] = 'eq'
                elif mutation == 'always_output': guard['alwaysOutputData'] = False
                else: next(node for node in broken['nodes'] if node['name'] == 'Отметить занятую дату')['parameters']['jsonBody'] = '{}'
                broken_graph = {k: broken[k] for k in ('nodes', 'connections', 'settings')}
                broken_digest = hashlib.sha256(json.dumps(broken_graph, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')).hexdigest()
                with self.assertRaises(ValueError): activate_edit_for_reviewed_graph(self.vault, broken, broken_digest)
        activate_edit_for_reviewed_graph(self.vault, workflow, digest)
        activate_runtime(self.vault)
        self.assertEqual(activation(self.vault)['edit_version'], version)

    def test_restored_vault_fails_closed_even_if_marker_was_preserved(self):
        import sqlite3
        from contextlib import closing
        compare_and_save(self.vault, 0, '10:00', '12:00')
        create_claim_token(self.vault)
        activate_runtime(self.vault)
        self.assertIsNotNone(activation(self.vault))
        backup = os.path.join(self.tmp.name, 'restored.sqlite')
        with closing(sqlite3.connect(self.vault.path)) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        self.assertIsNotNone(activation(self.vault))
        gc.collect()
        os.replace(backup, self.vault.path)
        self.assertTrue(restore_blocked(self.vault))
        self.assertIsNone(activation(self.vault))
        with self.assertRaises(ValueError): activate_runtime(self.vault)

    def test_wal_checkpoint_and_process_restart_keep_identity(self):
        import sqlite3
        compare_and_save(self.vault, 0, '10:00', '12:00')
        create_claim_token(self.vault)
        activate_runtime(self.vault)
        with sqlite3.connect(self.vault.path) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE synthetic_wal (value INTEGER)')
            db.execute('INSERT INTO synthetic_wal VALUES (1)')
            db.commit()
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        reopened = Vault(self.vault.path, self.key)
        self.assertIsNotNone(activation(reopened))
        self.assertFalse(restore_blocked(reopened))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux no-follow checks')
    def test_identity_rejects_symlinked_state_directory(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        create_claim_token(self.vault)
        target = os.path.join(self.tmp.name, 'other')
        os.mkdir(target, 0o700)
        os.symlink(target, os.path.join(self.tmp.name, 'schedule-private'))
        with self.assertRaises(ValueError): activate_runtime(self.vault)
        self.assertIsNone(activation(self.vault))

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

    def test_skip_is_idempotent_and_never_reopens_generation(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        due = datetime.fromisoformat('2026-11-29T10:00:00+03:00')
        claim_due(self.vault, '12345', due)
        self.assertEqual(skip_claim(self.vault, '12345', '2026-11-29', 2, due), {'skipped': False})
        self.assertEqual(skip_claim(self.vault, '12345', '2026-11-29', 1, due), {'skipped': True})
        self.assertEqual(skip_claim(self.vault, '12345', '2026-11-29', 1, due), {'skipped': True})
        self.assertEqual(begin_claim(self.vault, '12345', '2026-11-29', 1, due), {'begun': False})
        self.assertEqual(claim_due(self.vault, '12345', due), {'claimed': False})
        self.assertEqual(latest_claim(self.vault, '12345', due)['state'], 'skipped_existing')

    def test_skip_racing_with_begin_has_one_winner(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        due = datetime.fromisoformat('2026-11-29T10:00:00+03:00')
        claim_due(self.vault, '12345', due)
        with ThreadPoolExecutor(max_workers=2) as pool:
            begin = pool.submit(begin_claim, self.vault, '12345', '2026-11-29', 1, due)
            skip = pool.submit(skip_claim, self.vault, '12345', '2026-11-29', 1, due)
            begun, skipped = begin.result()['begun'], skip.result()['skipped']
        self.assertEqual(int(begun) + int(skipped), 1)
        if begun:
            self.assertFalse(skip_claim(self.vault, '12345', '2026-11-29', 1, due)['skipped'])
            self.assertTrue(finish_claim(self.vault, '12345', '2026-11-29', 1, due)['finished'])
            self.assertFalse(skip_claim(self.vault, '12345', '2026-11-29', 1, due)['skipped'])
        else:
            self.assertFalse(finish_claim(self.vault, '12345', '2026-11-29', 1, due)['finished'])

    def test_skip_wins_over_deadline_missed_after_day_guard(self):
        compare_and_save(self.vault, 0, '10:00', '12:00')
        due = datetime.fromisoformat('2026-11-29T10:00:00+03:00')
        deadline = datetime.fromisoformat('2026-11-29T12:00:00+03:00')
        for account in ('12345', '54321'):
            claim_due(self.vault, account, due)
        self.assertEqual(claim_due(self.vault, '12345', deadline), {'claimed': False})
        self.assertEqual(latest_claim(self.vault, '12345', deadline)['state'], 'missed')
        self.assertTrue(skip_claim(self.vault, '12345', '2026-11-29', 1, deadline)['skipped'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            expire = pool.submit(claim_due, self.vault, '54321', deadline)
            skip = pool.submit(skip_claim, self.vault, '54321', '2026-11-29', 1, deadline)
            self.assertEqual(expire.result(), {'claimed': False})
            self.assertTrue(skip.result()['skipped'])
        self.assertEqual(latest_claim(self.vault, '54321', deadline)['state'], 'skipped_existing')
        self.assertTrue(skip_claim(self.vault, '54321', '2026-11-29', 1, deadline)['skipped'])
        claim_due(self.vault, '98765', due)
        with ThreadPoolExecutor(max_workers=2) as pool:
            begin = pool.submit(begin_claim, self.vault, '98765', '2026-11-29', 1, deadline)
            skip = pool.submit(skip_claim, self.vault, '98765', '2026-11-29', 1, deadline)
            self.assertFalse(begin.result()['begun'])
            self.assertTrue(skip.result()['skipped'])
        self.assertEqual(latest_claim(self.vault, '98765', deadline)['state'], 'skipped_existing')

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
        # A previously saved schedule can predate validation. Keep its runtime
        # deadline protection so it can still be inspected and corrected.
        self.vault.save('content_factory_live_schedule', {'revision': 2, 'generation_time': '10:01', 'publication_time': '10:02'})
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
