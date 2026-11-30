import json
import unittest

import content_factory_analytics_ui as ui


class AnalyticsViewTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            'accounts': [{'id':'123','username':'shop_one'}, {'id':'456','username':'shop_two'}],
            'publications_status':'available',
            'publications':[
                {'account_id':'123','published_at':'2026-11-30T22:10:00Z','media_type':'image'},
                {'account_id':'456','published_at':'2026-12-01T09:30:00+03:00','media_type':'reel'},
                {'account_id':'123','published_at':None,'media_type':'image'}],
            'has_more':True, 'insights':{'status':'unavailable'}}

    def test_all_accounts_counts_observed_publications_and_qualifies_coverage(self):
        page = ui.render(self.data)
        self.assertIn('Публикаций в загруженной очереди: <strong>2</strong>', page)
        self.assertIn('01.12.2026</th><td>2</td>', page)
        self.assertIn('Показана часть очереди', page)
        self.assertIn('Просмотры и охват недоступны', page)
        self.assertIn('name="instagram_account"', page)
        self.assertIn('Показать значения', page)

    def test_filter_and_missing_date(self):
        page = ui.render(self.data, '123')
        self.assertIn('value="123" selected', page)
        self.assertIn('01.12.2026</th><td>1</td>', page)
        self.assertNotIn('01.12.2026</th><td>2</td>', page)

    def test_unavailable_never_rendered_as_zero_and_html_escaped(self):
        self.data['accounts'][0]['username'] = '<script>'
        self.data['publications_status'] = 'unavailable'
        page = ui.render(self.data)
        self.assertIn('&lt;script&gt;', page)
        self.assertNotIn('<script>', page)
        self.assertNotIn('<strong>0</strong>', page)
        self.assertIn('Данные о публикациях недоступны', page)

    def test_individual_reach_does_not_add_audiences_and_unknown_is_not_zero(self):
        self.data['insights'] = {'status':'available', 'accounts':[
            {'instagram_account_id':'123','reach_status':'ok','views_status':'ok','since':'2026-12-01T00:00:00+03:00',
             'until':'2026-12-03T00:00:00+03:00','views_total':0,
             'reach_days_json':json.dumps([{'end_time':'2026-12-02T00:00:00+03:00','value':5}])},
            {'instagram_account_id':'456','reach_status':'ok','views_status':'ok','since':'2026-12-01T00:00:00+03:00',
             'until':'2026-12-03T00:00:00+03:00','views_total':9,
             'reach_days_json':json.dumps([{'end_time':'2026-12-02T00:00:00+03:00','value':7}])}]}
        page = ui.render(self.data)
        self.assertIn('02.12.2026</th><td>5</td>',page)
        self.assertIn('02.12.2026</th><td>7</td>',page)
        self.assertNotIn('02.12.2026</th><td>12</td>',page)
        self.assertIn('01.12.2026 – 03.12.2026: <strong>0</strong>',page)
        only_first = ui.render(self.data,'123')
        self.assertNotIn('02.12.2026</th><td>7</td>',only_first)


if __name__ == '__main__':
    unittest.main()
