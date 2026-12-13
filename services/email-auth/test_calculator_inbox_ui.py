import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import calculator_ui
import cost_catalog


class InboxLinkUiTests(unittest.TestCase):
    def setUp(self):
        self.store = SimpleNamespace(
            products=lambda: [dict(article='300020', name='Светильник <Улей>', status='active')],
            inbox=lambda: [dict(id=1, kind='new', marketplace='ozon', basis='create_article',
                                suggested_article='300026', product=dict(code='300026', name='Бутон'), fields={})])
        self.portal = SimpleNamespace(vault=SimpleNamespace(path='/tmp/fixture'),
                                      login=SimpleNamespace(origin='https://example.test'))

    def submit(self, values):
        values = {'csrf': 'csrf-token', 'action': 'inbox', **values}
        data = urlencode(values, doseq=True)
        with patch.object(calculator_ui.catalog, 'Store', return_value=self.store), \
             patch.object(calculator_ui.cost_sync, 'apply') as apply:
            calculator_ui.handle(self.portal, {'HTTP_ORIGIN': 'https://example.test'}, 'POST',
                                 ('owner', 'csrf-token'), {'view': 'inbox'}, lambda *_: data,
                                 lambda *a, **k: None, lambda *a: None)
            return apply.call_args

    def test_existing_products_are_selectable_and_escaped(self):
        page = calculator_ui._inbox(self.store, 'csrf-token')
        self.assertIn('name="target_existing"', page)
        self.assertIn('value="300020"', page)
        self.assertIn('Светильник &lt;Улей&gt;', page)
        self.assertIn('name="target"', page)

    def test_selected_article_is_sent_for_one_proposal(self):
        call = self.submit({'id': '1', 'decision': 'accept', 'target_existing': '300020'})
        self.assertEqual(call.args[1:4], ([1], 'accept', '300020'))

    def test_selection_rejects_multiple_proposals_and_unlisted_articles(self):
        for values in ({'id': ['1', '2'], 'decision': 'accept', 'target_existing': '300020'},
                       {'id': '1', 'decision': 'accept', 'target_existing': 'missing'},
                       {'id': '1', 'decision': 'accept', 'target_existing': '300020', 'target': '300026'}):
            with self.subTest(values=values), self.assertRaises(cost_catalog.CatalogError):
                self.submit(values)


if __name__ == '__main__':
    unittest.main()
