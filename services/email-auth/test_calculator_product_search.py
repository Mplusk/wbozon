from types import SimpleNamespace
import unittest

import calculator_ui


class CalculatorProductSearchTests(unittest.TestCase):
    def setUp(self):
        self.cards = [dict(article='internal-1', name='Светильник', status='draft', photos=[], links=[
            dict(marketplace='ozon', code='300021', marketplace_id='6522386577'),
            dict(marketplace='wb', code='wb-article', marketplace_id='123456'),
            dict(marketplace='wb', code='wb-article', marketplace_id='123457')])]
        self.incoming = [dict(kind='new', marketplace='ozon',
            product=dict(name='Красный <светильник>', code='pending-code', links=[
                dict(marketplace='ozon', code='pending-code', marketplace_id='987654')]))]
        self.inbox_calls = 0
        def inbox():
            self.inbox_calls += 1
            return self.incoming
        self.store = SimpleNamespace(products=lambda: self.cards, margins=lambda month: {},
                                     at=lambda article, day: None, inbox=inbox)

    def test_search_supports_internal_name_market_codes_and_ids(self):
        for value in ('internal-1', 'сВеТиЛьНиК', '300021', '6522386577', 'wb-article', '123457'):
            with self.subTest(value=value):
                page = calculator_ui._product_list(self.store, {'q': value})
                self.assertIn('internal-1</small>', page)
                self.assertNotIn('Товары по этим условиям не найдены.', page)
        page = calculator_ui._product_list(self.store, {'q': 'not-present'})
        self.assertIn('Товары по этим условиям не найдены.', page)
        page = calculator_ui._product_list(self.store, {'q': '300021', 'market': 'wb'})
        self.assertIn('internal-1</small>', page)
        page = calculator_ui._product_list(self.store, {'q': '300021', 'market': 'site'})
        self.assertIn('Товары по этим условиям не найдены.', page)

    def test_separate_marketplace_columns_and_safe_escaping(self):
        self.cards[0]['links'].append(dict(marketplace='ozon', code='<опасный>', marketplace_id='<sku>'))
        page = calculator_ui._product_list(self.store, {})
        self.assertIn('Артикул маркетплейса', page)
        self.assertIn('SKU / nmID', page)
        self.assertIn('Ozon · 300021', page)
        self.assertIn('Wildberries · wb-article', page)
        self.assertIn('Wildberries · 123456', page)
        self.assertIn('Wildberries · 123457', page)
        self.assertEqual(page.count('Wildberries · wb-article'), 1)
        self.assertIn('&lt;опасный&gt;', page)
        self.assertIn('&lt;sku&gt;', page)
        self.assertIn('ожидающие подтверждения', page)
        self.assertIn('view=inbox', page)
        self.assertEqual(self.inbox_calls, 0)

    def test_exact_pending_match_is_not_presented_as_a_created_card(self):
        for value in ('pending-code', '987654'):
            with self.subTest(value=value):
                page = calculator_ui._product_list(self.store, {'q': value})
                self.assertIn('Найдено во входящих', page)
                self.assertIn('соответствующие привязки ещё не все добавлены в калькулятор', page)
                self.assertIn('Красный &lt;светильник&gt;', page)
                self.assertIn('Ozon · pending-code', page)
                self.assertIn('Ozon · 987654', page)
                self.assertIn('Открыть входящие', page)
        page = calculator_ui._product_list(self.store, {'q': 'pending'})
        self.assertNotIn('Найдено во входящих', page)

    def test_exact_ozon_article_is_shown_only_as_pending_and_respects_filters(self):
        self.cards.clear()
        self.incoming[0]['product']['code'] = '300021'
        self.incoming[0]['product']['links'][0]['code'] = '300021'
        page = calculator_ui._product_list(self.store, {'q': '300021'})
        self.assertIn('Найдено во входящих', page)
        self.assertIn('Точное совпадение полного артикула или SKU', page)
        self.assertIn('соответствующие привязки ещё не все добавлены в калькулятор', page)
        self.assertIn('Товары по этим условиям не найдены.', page)
        self.assertNotIn('view=card&amp;article=300021', page)
        page = calculator_ui._product_list(self.store, {'q': '300021', 'market': 'ozon'})
        self.assertIn('Найдено во входящих', page)
        for extra in ({'market': 'wb'}, {'status': 'draft'}, {'status': 'active'},
                      {'cost': 'yes'}, {'cost': 'no'}):
            with self.subTest(extra=extra):
                page = calculator_ui._product_list(self.store, {'q': '300021', **extra})
                self.assertNotIn('Найдено во входящих', page)

    def test_inbox_lists_all_market_codes_and_identifiers(self):
        self.store.inbox = lambda: [dict(id=1, kind='new', marketplace='ozon', basis='conflicting_articles',
            suggested_article=None, product=dict(name='Товар', code='300021', links=[
                dict(marketplace='ozon', code='300021', marketplace_id='6522386577'),
                dict(marketplace='wb', code='wb-article', marketplace_id='123456')]), fields={})]
        page = calculator_ui._inbox(self.store, 'csrf')
        for expected in ('Внутренний артикул', 'Артикул маркетплейса', 'SKU / nmID', 'Ozon · 300021',
                         'Ozon · 6522386577', 'Wildberries · wb-article', 'Wildberries · 123456'):
            self.assertIn(expected, page)


if __name__ == '__main__':
    unittest.main()
