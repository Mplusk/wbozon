import unittest

import content_factory_ui


class ContentFactoryUiTests(unittest.TestCase):
    def test_unknown_data_is_not_reported_as_zero_or_connected(self):
        page = content_factory_ui.render()
        self.assertIn("Источник n8n: <strong>неизвестно</strong>", page)
        self.assertIn("Очередь недоступна", page)
        self.assertIn("Черновики недоступны", page)
        self.assertIn("Переходы и заказы требуют подключения", page)
        self.assertIn('type="button" disabled', page)
        self.assertNotIn('<form method="post"', page)

    def test_live_snapshot_is_escaped_and_zero_is_not_missing(self):
        page = content_factory_ui.render({
            "status": "ok",
            "workflow": {"status": "active"},
            "queue": {"status": "available", "items": [
                {"media_type": "image", "scheduled_at": "<soon>", "status": "ready"}]},
            "ideas": {"status": "available", "items": [{"title": "<script>alert(1)</script>"}]},
            "budget": {"status": "available", "monthly_budget_usd": 10},
            "analytics": {"accounts":[{"id":"123","username":"shop"}],
                          "insights":{"accounts":[{"instagram_account_id":"123",
                          "since":"2026-11-01T00:00:00Z","until":"2026-11-29T00:00:00Z",
                          "views_total":0,"views_status":"ok"}]}},
        })
        self.assertIn("Источник n8n: <strong>доступен (отдельные данные могут быть недоступны)</strong>", page)
        self.assertNotIn("&lt;soon&gt;", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertIn("<strong>0</strong>", page)
        self.assertIn("Переходы и заказы требуют подключения", page)
        self.assertIn("10 USD", page)
        self.assertIn('Настройка бюджета в n8n: <strong>неизвестно</strong>', page)

    def test_queue_dates_are_converted_to_moscow_and_invalid_values_hidden(self):
        page = content_factory_ui.render({"queue": {"status": "available", "items": [
            {"scheduled_at": "2026-11-27T09:00:00.000Z"},
            {"scheduled_at": "2026-11-27T09:00:00"},
            {"scheduled_at": "<script>"}]}})
        self.assertIn('27.11.2026 12:00 МСК', page)
        self.assertEqual(page.count(' · Недоступно · '), 2)
        self.assertNotIn('<script>', page)

    def test_budget_state_is_not_inferred_from_amount(self):
        for enabled, label in ((True, 'включён'), (False, 'выключен'), (None, 'неизвестно'), ('true', 'неизвестно')):
            page = content_factory_ui.render({"budget": {"status": "available", "monthly_budget_usd": 10, "enabled": enabled}})
            self.assertIn('Настройка бюджета в n8n: <strong>' + label + '</strong>', page)
            self.assertIn('Проверенное ограничение фактических', page)

    def test_unavailable_tables_do_not_display_old_items(self):
        page = content_factory_ui.render({"queue": {"status": "unavailable",
                                                   "items": [{"status": "ready"}]}})
        self.assertIn("Очередь недоступна", page)
        self.assertNotIn("ready", page)

    def test_connection_form_has_csrf_and_never_inserts_stored_key(self):
        page = content_factory_ui.render(
            {"api_key": "a-secret-token", "status": "ok"}, csrf='abc"><script>')
        self.assertIn('action="/settings/content-factory/connect"', page)
        self.assertIn('name="csrf" value="abc&quot;&gt;&lt;script&gt;"', page)
        self.assertIn('type="password" name="api_key"', page)
        self.assertIn('autocomplete="off"', page)
        self.assertIn('workflow:read', page)
        self.assertIn('dataTableRow:read', page)
        self.assertIn('пяти минут после входа', page)
        self.assertNotIn('a-secret-token', page)
        self.assertNotIn('<script>', page)

    def test_ai_drafts_and_active_models_are_separate_without_key_storage(self):
        page = content_factory_ui.render({
            'workflow': {'config': {'status': 'verified', 'models': {'text': 'gpt-current'}}},
            'ai_settings': {'text_model': 'gpt-test', 'image_model': '<bad>', 'video_model': ''},
            'api_key': 'never-print-this',
        }, csrf='safe-token')
        self.assertIn('action="/settings/content-factory/models"', page)
        self.assertNotIn('action="/settings/content-factory/ai-key"', page)
        self.assertIn('value="gpt-test"', page)
        self.assertIn('<option value="gpt-current"></option>', page)
        self.assertIn('value="&lt;bad&gt;"', page)
        self.assertIn('Настройка ключей через этот кабинет пока не подключена', page)
        self.assertIn('Требуется заменить сохранённую модель для поля «изображения»', page)
        self.assertNotIn('never-print-this', page)
        self.assertEqual(page.count('name="csrf" value="safe-token"'), 2)

    def test_catalog_offers_models_without_changing_saved_or_active_values(self):
        page = content_factory_ui.render({
            'workflow': {'config': {'status': 'verified', 'models': {'text': 'gpt-active'}}},
            'ai_settings': {'text_model': 'gpt-draft'},
            'model_catalog': {
                'openai': {'status': 'ready', 'updated_at': 0, 'ids': ['gpt-active', 'gpt-new', '<unsafe>']},
                'gemini': {'status': 'stale', 'updated_at': 0, 'ids': ['models/gemini-image'],
                           'last_attempt': {'attempted_at': 0, 'outcome': 'unavailable'}},
            },
        }, csrf='token')
        self.assertIn('value="gpt-draft"', page)
        self.assertEqual(page.count('<option value="gpt-active"></option>'), 1)
        self.assertIn('<option value="gpt-new"></option>', page)
        self.assertIn('<option value="models/gemini-image"></option>', page)
        self.assertNotIn('<unsafe>', page)
        self.assertIn('01.01.1970 03:00 МСК', page)
        self.assertIn('Список мог устареть', page)
        self.assertIn('Последняя попытка обновления Gemini не удалась', page)
        self.assertIn('совместимость с конвейером и стоимость не проверены', page)
        self.assertIn('Обновление списка не меняет выбранные модели', page)

    def test_openai_image_selection_is_reported_as_applied_only_with_its_published_branch(self):
        config = {'status':'partial', 'reads_selected_models':True}
        data = {'workflow':{'config':config}, 'ai_settings':{'text_model':'gpt-6.2-sol',
                'image_model':'gpt-image-2.6-sunburst','video_model':''}}
        self.assertIn('пока не подтверждено', content_factory_ui.render(data, csrf='token'))
        config['reads_openai_image'] = True
        page = content_factory_ui.render(data, csrf='token')
        self.assertIn('<li>Изображения: gpt-image-2.6-sunburst</li>', page)
        self.assertIn('Каждый новый запуск генерации', page)

    def test_catalog_suggestions_avoid_unrelated_modalities(self):
        catalog = {
            'openai': {'status':'ready', 'updated_at':0,
                       'ids':['gpt-5', 'gpt-image-test', 'sora-test', 'gpt-audio-test', 'text-embedding-3-small']},
            'gemini': {'status':'ready', 'updated_at':0,
                       'ids':['models/gemini-text', 'models/gemini-image', 'models/veo-test', 'models/gemini-omni-test']},
        }
        page = content_factory_ui.render({'model_catalog':catalog}, csrf='token')
        self.assertIn('<option value="gpt-5"></option>', page)
        self.assertNotIn('<option value="gpt-audio-test"></option>', page)
        self.assertNotIn('<option value="text-embedding-3-small"></option>', page)
        self.assertNotIn('<option value="models/gemini-text"></option>', page)
        self.assertEqual(page.count('<option value="gpt-image-test"></option>'), 1)
        self.assertNotIn('<option value="sora-test"></option>', page)
        self.assertIn('<option value="models/gemini-image"></option>', page)
        self.assertNotIn('<option value="models/veo-test"></option>', page)
        self.assertIn('<option value="models/gemini-omni-test"></option>', page)
        self.assertIn('предварительно отобраны по названию', page)

    def test_large_openai_catalog_does_not_hide_gemini(self):
        catalog = {'openai': {'status':'ready', 'updated_at':0,
                              'ids':['gpt-model-' + str(n) for n in range(1000)]},
                   'gemini': {'status':'ready', 'updated_at':0, 'ids':['models/gemini-image']}}
        page = content_factory_ui.render({'model_catalog':catalog}, csrf='token')
        self.assertIn('<option value="models/gemini-image"></option>', page)

    def test_only_verified_or_partial_published_config_is_rendered(self):
        config = {"status": "partial", "generation_time": "10:00", "timezone": "Europe/Moscow",
                  "poll_cron": "*/5 * * * *",
                  "models": {"text": "gpt-model", "image": "<model>", "video": None}}
        page = content_factory_ui.render({"workflow": {"config": config},
                                          "queue": {"status": "available", "items": [
                                              {"status": "ready"}], "has_more": True},
                                          "ideas": {"status": "available", "items": [
                                              {"title": "Тест"}], "has_more": True}})
        self.assertIn("<dt>Создание контента</dt><dd>10:00</dd>", page)
        self.assertIn("<dt>Публикация</dt><dd>Недоступно</dd>", page)
        self.assertIn("Каждые 5 минут", page)
        self.assertIn("gpt-model", page)
        self.assertIn("&lt;model&gt;", page)
        self.assertEqual(page.count("Есть и другие записи"), 2)
        config["status"] = "unavailable"
        page = content_factory_ui.render({"workflow": {"config": config}})
        self.assertNotIn("10:00", page)
        self.assertNotIn("gpt-model", page)

    def test_budget_only_gateway_is_described_as_budget_control(self):
        page=content_factory_ui.render({},csrf='c'*32,write_token_setup=True,budget_gateway_configured=True)
        self.assertIn('оценочный бюджет фабрики',page)
        self.assertIn('dataTableRow:update',page)
        self.assertIn('не гарантирует остановку списаний',page)
        self.assertNotIn('credential:update',page)
        self.assertIn('Включить управление фабрикой',page)


if __name__ == "__main__":
    unittest.main()
