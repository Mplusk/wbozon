import unittest

import content_factory_schedule_ui
import content_factory_ui


class ScheduleUiTests(unittest.TestCase):
    def test_editor_requires_ready_backend_and_csrf(self):
        for ready, csrf in ((False, 'token'), (True, None), (True, '')):
            page = content_factory_schedule_ui.render({}, csrf, ready=ready)
            self.assertIn('disabled', page)
            self.assertNotIn('<form', page)

    def test_editor_escapes_token_and_uses_only_valid_times(self):
        page = content_factory_schedule_ui.render(
            {'generation_time': '10:15', 'publication_time': '<script>', 'revision': 3},
            'token"<script>', ready=True)
        self.assertIn('name="generation_time" value="10:15"', page)
        self.assertIn('name="revision" value="3"', page)
        self.assertIn('name="publication_time" value=""', page)
        self.assertIn('value="token&quot;&lt;script&gt;"', page)
        self.assertNotIn('<script>', page)
        self.assertIn('применяется к новым задачам', page)
        self.assertIn('Пока конвейер работает', page)
        self.assertIn('публикация может выйти позже', page)
        self.assertIn('запуск может быть пропущен', page)
        self.assertIn('запланирована на следующий день', page)
        self.assertIn('при создании в 10:01 укажите публикацию не раньше 10:06', page)

    def test_invalid_revision_disables_editor(self):
        for revision in (None, -1, True, '3'):
            page = content_factory_schedule_ui.render({'revision': revision}, 'token', ready=True)
            self.assertNotIn('<form', page)

    def test_skipped_existing_is_visible(self):
        page = content_factory_ui.render({'schedule_claim': {'state': 'skipped_existing', 'scheduled_at': '2026-11-29T12:00:00+03:00'}})
        self.assertIn('На эту дату уже есть запись публикации', page)

    def test_claim_status_is_readable_and_ignores_untrusted_values(self):
        page = content_factory_ui.render({'schedule_claim': {
            'state': 'needs_attention', 'scheduled_at': '2026-11-29T09:00:00Z',
            'error': '<secret>'}})
        self.assertIn('требуется сверка в n8n', page)
        self.assertIn('29.11.2026 12:00 МСК', page)
        self.assertNotIn('<secret>', page)
        page = content_factory_ui.render({'schedule_claim': {'state': '<script>'}})
        self.assertNotIn('<script>', page)
        self.assertNotIn('Последняя задача', page)
        page = content_factory_ui.render({'schedule_claim': {'state': 'missed'}})
        self.assertIn('время публикации прошло до начала генерации', page)

    def test_current_and_past_unresolved_are_shown_separately(self):
        page = content_factory_ui.render({
            'schedule_claim': {'local_date': '2026-11-30', 'state': 'completed',
                               'scheduled_at': '2026-11-30T09:00:00Z'},
            'schedule_unresolved': [
                {'local_date': '2026-11-29', 'state': 'needs_attention',
                 'scheduled_at': '2026-11-29T09:00:00Z'},
                {'local_date': '2026-11-28', 'state': 'missed',
                 'scheduled_at': '2026-11-28T09:00:00Z'},
                {'local_date': '2026-11-27', 'state': '<script>'},
            ],
        })
        self.assertIn('Последняя задача: поставлено в очередь', page)
        self.assertIn('Прошлые задачи, требующие внимания:', page)
        self.assertIn('29.11.2026 12:00 МСК', page)
        self.assertIn('28.11.2026 12:00 МСК', page)
        self.assertNotIn('<script>', page)

    def test_restored_vault_shows_reconciliation_notice_only_when_blocked(self):
        page = content_factory_ui.render({'schedule_restore_blocked': True})
        self.assertIn('Обнаружено восстановление хранилища', page)
        self.assertIn('сверить историю запусков n8n и очередь публикаций', page)
        for value in (False, None, 'true'):
            page = content_factory_ui.render({'schedule_restore_blocked': value})
            self.assertNotIn('Обнаружено восстановление хранилища', page)


if __name__ == '__main__':
    unittest.main()
